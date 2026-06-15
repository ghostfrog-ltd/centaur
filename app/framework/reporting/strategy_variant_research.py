from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
import hashlib
import json
from statistics import mean, median
from time import monotonic
from typing import Any

from app.framework.engine.candidate_engine import rank_candidates
from app.framework.engine.replay import (
    _eligible_replay_timestamps,
    _enrich_replay_candidates_with_technicals,
    _max_checkpoint_window_minutes,
    _recent_strategy_keys,
    _replay_tick_id,
    _safe_slug,
    _supported_checkpoint_windows,
    _timeframe_to_minutes,
)
from app.framework.engine.shadow import build_shadow_proposals, evaluate_shadow_checkpoint
from app.framework.reporting.console import ScreenLogger
from app.framework.runtime.settings import RuntimeConfig, load_runtime_config
from app.framework.storage.usage import UsageLedger
from app.framework.strategies.base import StrategyProfile
from app.framework.strategies.common import liquidity_component
from app.framework.strategies.registry import build_strategy_registry


SAFE_RECOMMENDED_STATUS = (
    "pending",
    "evaluated",
    "rejected",
    "paper_candidate_requires_manual_approval",
)
_GENERATED_CANDIDATE_METADATA_KEY = "__research_candidate_metadata__"
_NEAR_MISS_RESEARCH_CANDIDATE_STATUS = "near_miss_research_candidate"


class StrategyVariantResearchService:
    """Research-only strategy variant generation and replay evaluation."""

    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
        logger: ScreenLogger | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        replay_budget_seconds = max(
            1,
            int(getattr(self.config, "research_runtime_budget_seconds", 20) or 20),
        )
        self.usage_ledger = usage_ledger or UsageLedger(
            config=self.config,
            query_timeout_ms=min(60_000, replay_budget_seconds * 1_000),
            lock_timeout_ms=min(10_000, max(1_000, replay_budget_seconds * 250)),
        )
        self.logger = logger or ScreenLogger()

    def safe_variable_params(
        self,
        *,
        base_strategy_id: str = "mean_reversion.snapback",
        profile_id: str = "snapback",
        timeframe: str = "15Min",
    ) -> list[dict[str, Any]]:
        baseline = self._resolve_profile(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        if base_strategy_id == "crypto_momentum.trend":
            return [
                {
                    "name": "min_movement_pct",
                    "current": baseline.parameters["min_movement_pct"],
                    "reason": "controls how much positive movement is required before momentum logic activates",
                },
                {
                    "name": "max_movement_pct",
                    "current": baseline.parameters["max_movement_pct"],
                    "reason": "caps stretched continuation entries so replay can test whether late entries are the problem",
                },
                {
                    "name": "min_discovery_score",
                    "current": baseline.parameters["min_discovery_score"],
                    "reason": "tightens or loosens the existing discovery evidence gate within the same family",
                },
                {
                    "name": "min_trade_count",
                    "current": baseline.parameters["min_trade_count"],
                    "reason": "adjusts the liquidity floor without changing the strategy family",
                },
                {
                    "name": "stop_loss_pct",
                    "current": baseline.stop_loss_pct,
                    "reason": "tests conservative crypto momentum risk distance in replay only",
                },
                {
                    "name": "target_multiple",
                    "current": baseline.target_multiple,
                    "reason": "tests whether winner size is constrained by the current target multiple",
                },
                {
                    "name": "holding_window_minutes",
                    "current": baseline.holding_window_minutes,
                    "reason": "research-only replay hold override for diagnosing whether exits are too early or too late",
                },
            ]
        if str(baseline.family or "") == "crypto_pullback":
            return [
                {
                    "name": "max_pullback_pct",
                    "current": baseline.parameters["max_pullback_pct"],
                    "reason": "controls how deep a downside move can be before the watch-only crypto pullback profile stops considering it a comparable setup",
                },
                {
                    "name": "min_discovery_score",
                    "current": baseline.parameters["min_discovery_score"],
                    "reason": "keeps weak discovery evidence from entering the same crypto pullback watch family",
                },
                {
                    "name": "preferred_min_trade_count",
                    "current": baseline.parameters["preferred_min_trade_count"],
                    "reason": "tests whether a higher crypto trade-count preference improves replay quality without changing the research-only execution boundary",
                },
                {
                    "name": "stop_loss_pct",
                    "current": baseline.stop_loss_pct,
                    "reason": "adjusts the existing crypto pullback risk distance conservatively in replay only",
                },
                {
                    "name": "target_multiple",
                    "current": baseline.target_multiple,
                    "reason": "adjusts the current crypto pullback recovery target without introducing new indicators",
                },
                {
                    "name": "holding_window_minutes",
                    "current": baseline.holding_window_minutes,
                    "reason": "research-only replay hold override for diagnosing whether the watch window is too short for slower crypto pullback reversals",
                },
            ]
        if str(baseline.family or "") == "crypto_research" and profile_id == "dip_rebound":
            return [
                {
                    "name": "min_pullback_pct",
                    "current": baseline.parameters["min_pullback_pct"],
                    "reason": "tests whether the crypto dip rebound profile activates too early on shallow pullbacks.",
                },
                {
                    "name": "max_pullback_pct",
                    "current": baseline.parameters["max_pullback_pct"],
                    "reason": "tests whether deeper crypto dips should still be considered comparable rebound setups.",
                },
                {
                    "name": "min_discovery_score",
                    "current": baseline.parameters["min_discovery_score"],
                    "reason": "keeps weak discovery evidence from entering the same crypto research family.",
                },
                {
                    "name": "min_trade_count",
                    "current": baseline.parameters["min_trade_count"],
                    "reason": "tests whether a higher liquidity floor improves replay quality for dip rebound evidence.",
                },
                {
                    "name": "min_volume_gbp",
                    "current": baseline.parameters["min_volume_gbp"],
                    "reason": "tests whether the existing crypto notional-volume floor is filtering too much or too little dip rebound evidence.",
                },
                {
                    "name": "max_spread_pct",
                    "current": baseline.parameters["max_spread_pct"],
                    "reason": "tests whether the current spread ceiling is allowing fragile crypto dip setups into replay.",
                },
                {
                    "name": "stop_loss_pct",
                    "current": baseline.stop_loss_pct,
                    "reason": "adjusts the current crypto dip rebound risk distance conservatively in replay only.",
                },
                {
                    "name": "target_multiple",
                    "current": baseline.target_multiple,
                    "reason": "tests whether the current rebound target is too ambitious or too conservative.",
                },
                {
                    "name": "holding_window_minutes",
                    "current": baseline.holding_window_minutes,
                    "reason": "research-only replay hold override for diagnosing whether rebounds need more time to resolve.",
                },
            ]
        if (
            str(baseline.family or "") == "crypto_research"
            and (
                profile_id == "liquidation_wick_reclaim"
                or profile_id.startswith("liquidation_wick_reclaim_")
            )
        ):
            return [
                {
                    "name": "min_body_reclaim_ratio",
                    "current": baseline.parameters["min_body_reclaim_ratio"],
                    "reason": "controls how much of the flush bar range must be reclaimed before replay can count a wick-reclaim setup.",
                },
                {
                    "name": "reclaim_mode",
                    "current": baseline.parameters.get("reclaim_mode", "body_reclaim"),
                    "reason": "research-only selector for body, close-price, partial, wick-midpoint, or next-bar reclaim definitions.",
                },
                {
                    "name": "min_close_to_high_ratio",
                    "current": baseline.parameters["min_close_to_high_ratio"],
                    "reason": "keeps the default body-reclaim variant near the bar high.",
                },
                {
                    "name": "max_close_below_vwap_pct",
                    "current": baseline.parameters["max_close_below_vwap_pct"],
                    "reason": "requires reclaimed price to be near VWAP without changing paper/live gates.",
                },
                {
                    "name": "min_volume_ratio",
                    "current": baseline.parameters["min_volume_ratio"],
                    "reason": "keeps the same relative-volume participation filter.",
                },
                {
                    "name": "min_atr_pct",
                    "current": baseline.parameters["min_atr_pct"],
                    "reason": "keeps the same volatility floor for liquidation-wick replay.",
                },
                {
                    "name": "holding_window_minutes",
                    "current": baseline.holding_window_minutes,
                    "reason": "research-only replay hold override for diagnosing whether wick reclaims need more time to resolve.",
                },
            ]
        params: list[dict[str, Any]] = []
        if "max_movement_pct" in baseline.parameters:
            params.append(
                {
                    "name": "max_movement_pct",
                    "current": baseline.parameters["max_movement_pct"],
                    "reason": "controls how deep the pullback must be before the strategy activates",
                }
            )
        if "min_discovery_score" in baseline.parameters:
            params.append(
                {
                    "name": "min_discovery_score",
                    "current": baseline.parameters["min_discovery_score"],
                    "reason": "keeps weak discovery evidence from entering the same strategy family",
                }
            )
        if "min_trade_count" in baseline.parameters:
            params.append(
                {
                    "name": "min_trade_count",
                    "current": baseline.parameters["min_trade_count"],
                    "reason": "tightens or loosens the existing liquidity floor without changing semantics",
                }
            )
        params.extend(
            [
                {
                    "name": "stop_loss_pct",
                    "current": baseline.stop_loss_pct,
                    "reason": "adjusts existing risk distance conservatively inside the same family",
                },
                {
                    "name": "target_multiple",
                    "current": baseline.target_multiple,
                    "reason": "adjusts the current take-profit multiple without adding new indicators",
                },
            ]
        )
        if "min_expected_net_move_pct" in baseline.parameters:
            params.append(
                {
                    "name": "min_expected_net_move_pct",
                    "current": baseline.parameters["min_expected_net_move_pct"],
                    "reason": "keeps cost-aware variants from taking moves too small to survive friction",
                }
            )
        params.append(
            {
                "name": "holding_window_minutes",
                "current": baseline.holding_window_minutes,
                "reason": "research-only replay hold override for diagnosing whether exits are too early or too late",
            }
        )
        return params

    def run_research(
        self,
        *,
        base_strategy_id: str = "mean_reversion.snapback",
        profile_id: str = "snapback",
        timeframe: str = "15Min",
        created_by: str = "strategy_variant_research",
        bounded_diagnosis: bool = False,
        max_symbols: int | None = None,
        max_variants: int | None = None,
        max_replay_days: int | None = None,
        max_runtime_seconds: int | None = None,
        smoke_mode: bool = False,
        existing_data_only: bool = False,
        skip_coverage_scan: bool = False,
    ) -> dict[str, Any]:
        started_at_monotonic = monotonic()
        candidate_snapshot_before = self._generated_candidate_snapshot(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        generated_candidate_id = str(candidate_snapshot_before.get("candidate_id", "") or "")
        profile = self._resolve_profile(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        persisted_base_strategy_id = self._persisted_base_strategy_id(
            requested_base_strategy_id=base_strategy_id,
            profile=profile,
        )
        now = datetime.now().astimezone()
        replay_budget_seconds = max(
            1,
            int(
                max_runtime_seconds
                or getattr(self.config, "research_runtime_budget_seconds", 20)
                or 20
            ),
        )
        if generated_candidate_id and max_runtime_seconds is None:
            replay_budget_seconds = max(
                replay_budget_seconds,
                int(getattr(self.config, "forced_one_shot_research_max_runtime_seconds", 120) or 120),
            )
        runtime_deadline = monotonic() + replay_budget_seconds
        resolved_max_symbols = self._resolve_max_symbols(
            max_symbols=max_symbols,
            bounded_diagnosis=bounded_diagnosis,
            smoke_mode=smoke_mode,
        )
        resolved_max_variants = self._resolve_max_variants(
            max_variants=max_variants,
            smoke_mode=smoke_mode,
        )
        replay_days = max(
            1,
            int(
                max_replay_days
                or getattr(
                    self.config,
                    "diagnosis_replay_default_days" if bounded_diagnosis else "historical_replay_default_days",
                    getattr(self.config, "historical_replay_default_days", 30),
                )
                or getattr(self.config, "historical_replay_default_days", 30)
            ),
        )
        if smoke_mode:
            replay_days = min(replay_days, 3)
        shared_end_at = now
        shared_start_at = now - timedelta(days=replay_days)
        generated_full_replay_scope: dict[str, Any] = {}
        generated_replay_context: dict[str, Any] = {}
        force_full_history_replay = False
        if generated_candidate_id and not smoke_mode and not bounded_diagnosis:
            generated_full_replay_scope = self._generated_candidate_full_replay_scope(
                profile=profile,
                timeframe=timeframe,
            )
            generated_replay_context = {
                "candidate_id": generated_candidate_id,
                "metadata": self._generated_candidate_metadata_for_identity(
                    base_strategy_id=base_strategy_id,
                    profile_id=profile_id,
                    timeframe=timeframe,
                ),
                "full_replay_requested": "yes",
                "full_replay_scope": generated_full_replay_scope,
            }
            if generated_full_replay_scope.get("full_replay_possible"):
                shared_start_at = generated_full_replay_scope["start_at"]
                shared_end_at = generated_full_replay_scope["end_at"]
                scope_symbols = list(generated_full_replay_scope.get("configured_universe_symbols", []) or [])
                if scope_symbols:
                    resolved_max_symbols = len(scope_symbols)
                force_full_history_replay = True
        history_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
        variants = self._ensure_variants(
            profile=profile,
            persisted_base_strategy_id=persisted_base_strategy_id,
            timeframe=timeframe,
            created_at=now,
            created_by=created_by,
        )
        baseline_variant = next(
            item for item in variants if item["generation_reason"] == "baseline_profile"
        )
        variants = self._prioritize_variants_for_evaluation(
            base_strategy_id=persisted_base_strategy_id or profile.strategy_id,
            profile_id=profile.profile_id,
            timeframe=timeframe,
            baseline_variant_id=str(baseline_variant.get("variant_id", "") or ""),
            variants=variants,
        )
        if resolved_max_variants is not None and len(variants) > resolved_max_variants:
            challenger_variants = [
                item for item in variants if item["variant_id"] != baseline_variant["variant_id"]
            ]
            variants = [baseline_variant, *challenger_variants[: max(0, resolved_max_variants - 1)]]
        baseline = next(item for item in variants if item["generation_reason"] == "baseline_profile")
        baseline_metrics = self._evaluate_variant(
            profile=self._profile_from_variant(profile=profile, variant=baseline),
            variant=baseline,
            persisted_base_strategy_id=persisted_base_strategy_id,
            timeframe=timeframe,
            replay_id=f"variant-baseline-{now.strftime('%Y%m%d-%H%M%S')}",
            start_at=shared_start_at,
            end_at=shared_end_at,
            runtime_deadline=runtime_deadline,
            bounded_diagnosis=bounded_diagnosis,
            history_cache=history_cache,
            max_symbols=resolved_max_symbols,
            skip_coverage_scan=skip_coverage_scan or existing_data_only or smoke_mode or force_full_history_replay,
            force_full_history_replay=force_full_history_replay,
            max_replay_timestamps=0 if force_full_history_replay else None,
            generated_replay_context=generated_replay_context,
        )
        persisted = [
            self._persist_evaluation(
                evaluation=self._finalize_evaluation(
                    evaluation=baseline_metrics,
                    variant=baseline,
                    baseline=baseline_metrics,
                ),
            )
        ]
        if bounded_diagnosis:
            return {
                "base_strategy_id": base_strategy_id,
                "profile_id": profile_id,
                "timeframe": timeframe,
                "safe_variable_params": self.safe_variable_params(
                    base_strategy_id=base_strategy_id,
                    profile_id=profile_id,
                    timeframe=timeframe,
                ),
                "variants_generated": len(variants) - 1,
                "variants_total_including_baseline": len(variants),
                "baseline_variant_id": baseline["variant_id"],
                "baseline_metrics": persisted[0],
                "evaluations": persisted,
                "runtime_budget_seconds": replay_budget_seconds,
                "diagnosis_scope": "baseline_only_bounded_runtime",
                "runtime_duration_seconds": round(monotonic() - started_at_monotonic, 3),
            }
        for variant in variants:
            if variant["variant_id"] == baseline["variant_id"]:
                continue
            if runtime_deadline is not None and monotonic() >= runtime_deadline:
                break
            evaluation = self._evaluate_variant(
                profile=self._profile_from_variant(profile=profile, variant=variant),
                variant=variant,
                persisted_base_strategy_id=persisted_base_strategy_id,
                timeframe=timeframe,
                replay_id=f"variant-grid-{now.strftime('%Y%m%d-%H%M%S')}",
                start_at=shared_start_at,
                end_at=shared_end_at,
                runtime_deadline=runtime_deadline,
                bounded_diagnosis=bounded_diagnosis,
                history_cache=history_cache,
                max_symbols=resolved_max_symbols,
                skip_coverage_scan=skip_coverage_scan or existing_data_only or smoke_mode or force_full_history_replay,
                force_full_history_replay=force_full_history_replay,
                max_replay_timestamps=0 if force_full_history_replay else None,
                generated_replay_context=generated_replay_context,
            )
            persisted.append(
                self._persist_evaluation(
                    evaluation=self._finalize_evaluation(
                        evaluation=evaluation,
                        variant=variant,
                        baseline=baseline_metrics,
                    ),
                )
            )
        runtime_summary = self._research_runtime_summary(
            evaluations=persisted,
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        candidate_id = self._generated_candidate_id(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        candidate_update = self._persist_generated_candidate_execution_result(
            candidate_id=candidate_id,
            runtime_summary=runtime_summary,
            variants_generated=len(variants) - 1,
            evaluated_rows=persisted,
            snapshot_before=candidate_snapshot_before,
        )
        return {
            "candidate_id": candidate_id,
            "lifecycle_status": str(candidate_update.get("lifecycle_status_after", "") or "variant_research_pending"),
            "base_strategy_id": base_strategy_id,
            "profile_id": profile_id,
            "timeframe": timeframe,
            "safe_variable_params": self.safe_variable_params(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            ),
            "variants_generated": len(variants) - 1,
            "variants_total_including_baseline": len(variants),
            "baseline_variant_id": baseline["variant_id"],
            "baseline_metrics": persisted[0],
            "evaluations": persisted,
            "evaluated_variant_ids": [
                str(item.get("variant_id", "") or "") for item in persisted
            ],
            "evaluated_variant_results": [
                {
                    "variant_id": str(item.get("variant_id", "") or ""),
                    "generation_reason": str(
                        (
                            dict(item.get("raw_json", {}) or item.get("raw", {}) or {})
                            .get("generation_reason", "")
                        )
                        or ""
                    ),
                    "evaluated_at": item.get("evaluated_at"),
                    "score": float(item.get("net_return_after_costs", 0.0) or 0.0),
                    "sample_size": int(item.get("sample_size", 0) or 0),
                    "net_return": float(item.get("net_return_after_costs", 0.0) or 0.0),
                    "win_rate": float(item.get("win_rate", 0.0) or 0.0),
                    "signal_funnel": dict(
                        (
                            dict(
                                (
                                    dict(item.get("raw_json", {}) or item.get("raw", {}) or {})
                                    .get("diagnostics", {})
                                )
                                or {}
                            )
                            .get("signal_funnel", {})
                        )
                        or {}
                    ),
                    "failure_reasons": self.explain_variant_failure(item),
                }
                for item in persisted
            ],
            "runtime_budget_seconds": replay_budget_seconds if bounded_diagnosis else None,
            "runtime_duration_seconds": round(monotonic() - started_at_monotonic, 3),
            "max_symbols_applied": resolved_max_symbols,
            "max_variants_applied": resolved_max_variants,
            "max_replay_days_applied": replay_days,
            "full_history_replay_requested": "yes" if generated_replay_context else "no",
            "full_history_replay_scope": {
                key: (value.isoformat() if isinstance(value, datetime) else value)
                for key, value in generated_full_replay_scope.items()
            } if generated_full_replay_scope else {},
            "existing_data_only": "yes" if existing_data_only else "no",
            "skip_coverage_scan": "yes" if (skip_coverage_scan or existing_data_only or smoke_mode or force_full_history_replay) else "no",
            "smoke_mode": "yes" if smoke_mode else "no",
            **candidate_update,
            **runtime_summary,
        }

    def diagnose_variants(
        self,
        *,
        base_strategy_id: str = "mean_reversion.snapback",
        profile_id: str = "snapback",
        timeframe: str = "15Min",
    ) -> dict[str, Any]:
        definitions = self.usage_ledger.list_strategy_variant_definitions(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        evaluations = self.usage_ledger.list_strategy_variant_evaluations(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            limit=500,
        )
        latest_by_variant: dict[str, dict[str, Any]] = {}
        for evaluation in evaluations:
            variant_id = str(evaluation.get("variant_id", "") or "")
            if variant_id and variant_id not in latest_by_variant:
                latest_by_variant[variant_id] = evaluation
        baseline_definition = next(
            (item for item in definitions if item.get("generation_reason") == "baseline_profile"),
            None,
        )
        baseline_variant_id = str((baseline_definition or {}).get("variant_id", "") or "")
        baseline_evaluation = latest_by_variant.get(baseline_variant_id, {})
        baseline_raw = dict(baseline_evaluation.get("raw_json", {}) or {})
        baseline_decision_hash = str((baseline_raw.get("diagnostics", {}) or {}).get("decision_set_hash", "") or "")
        baseline_metrics_fingerprint = self._metrics_fingerprint(baseline_evaluation)
        rows: list[dict[str, Any]] = []
        for definition in definitions:
            variant_id = str(definition.get("variant_id", "") or "")
            evaluation = latest_by_variant.get(variant_id, {})
            raw = dict(evaluation.get("raw_json", {}) or {})
            diagnostics = dict(raw.get("diagnostics", {}) or {})
            metrics_fingerprint = self._metrics_fingerprint(evaluation)
            rows.append(
                {
                    "variant_id": variant_id,
                    "generation_reason": str(definition.get("generation_reason", "") or ""),
                    "params_json": dict(definition.get("params_json", {}) or {}),
                    "params_hash": str(diagnostics.get("params_hash", self._params_hash(dict(definition.get("params_json", {}) or {}))) or ""),
                    "generated_signal_count": int(diagnostics.get("generated_signal_count", 0) or 0),
                    "generated_proposal_count": int(diagnostics.get("generated_proposal_count", 0) or 0),
                    "usable_decision_count": int(diagnostics.get("usable_decision_count", 0) or 0),
                    "data_adequacy": dict(diagnostics.get("data_adequacy", {}) or {}),
                    "rejected_by_param_filter_count": int(diagnostics.get("rejected_by_param_filter_count", 0) or 0),
                    "symbols_with_decisions": list(diagnostics.get("symbols_with_decisions", []) or []),
                    "first_decision_fingerprint": str(diagnostics.get("first_decision_fingerprint", "") or ""),
                    "decision_set_hash": str(diagnostics.get("decision_set_hash", "") or ""),
                    "metrics_fingerprint": metrics_fingerprint,
                    "decision_set_differs_from_baseline": (
                        bool(baseline_decision_hash)
                        and str(diagnostics.get("decision_set_hash", "") or "") != baseline_decision_hash
                    ),
                    "metrics_differ_from_baseline": (
                        bool(baseline_metrics_fingerprint)
                        and metrics_fingerprint != baseline_metrics_fingerprint
                    ),
                    "warning": self._diagnostic_warning(
                        variant_id=variant_id,
                        baseline_variant_id=baseline_variant_id,
                        params_hash=str(diagnostics.get("params_hash", "") or ""),
                        baseline_params_hash=str((baseline_raw.get("diagnostics", {}) or {}).get("params_hash", "") or ""),
                        decision_set_hash=str(diagnostics.get("decision_set_hash", "") or ""),
                        baseline_decision_set_hash=baseline_decision_hash,
                        metrics_fingerprint=metrics_fingerprint,
                        baseline_metrics_fingerprint=baseline_metrics_fingerprint,
                    ),
                    "recommended_status": str(evaluation.get("recommended_status", "pending") or "pending"),
                }
            )
        return {
            "title": "Strategy Variant Diagnostics",
            "base_strategy_id": base_strategy_id,
            "profile_id": profile_id,
            "timeframe": timeframe,
            "baseline_variant_id": baseline_variant_id,
            "baseline_params_hash": str((baseline_raw.get("diagnostics", {}) or {}).get("params_hash", "") or ""),
            "rows": rows,
            "safety_statement": "Research-only diagnostic. No paper or live approval has been changed.",
        }

    def explain_variant_failure(self, evaluation: dict[str, Any] | None) -> list[str]:
        if not evaluation:
            return ["missing_evaluation"]
        reasons: list[str] = []
        min_proposals = int(getattr(self.config, "research_min_proposals", 1) or 1)
        min_net_return = float(getattr(self.config, "research_min_net_return_pct", 0.0) or 0.0)
        min_win_rate = float(getattr(self.config, "research_min_net_win_rate", 0.0) or 0.0)
        sample_size = int(evaluation.get("sample_size", 0) or 0)
        net_return = float(evaluation.get("net_return_after_costs", 0.0) or 0.0)
        win_rate = float(evaluation.get("win_rate", 0.0) or 0.0)
        drawdown = evaluation.get("drawdown")
        target_hits = int(evaluation.get("target_hit_count", 0) or 0)
        stop_hits = int(evaluation.get("stop_hit_count", 0) or 0)
        time_exits = int(evaluation.get("time_exit_count", 0) or 0)
        raw_payload = dict(evaluation.get("raw_json", {}) or evaluation.get("raw", {}) or {})
        diagnostics = dict(raw_payload.get("diagnostics", {}) or {})
        data_adequacy = dict(diagnostics.get("data_adequacy", {}) or {})
        signal_funnel = dict(diagnostics.get("signal_funnel", {}) or {})
        symbols_with_decisions = list(diagnostics.get("symbols_with_decisions", []) or evaluation.get("symbols_tested", []) or [])
        zero_decision_reason = str(data_adequacy.get("zero_decision_reason", "") or "")
        candidates_evaluated = int(evaluation.get("candidates_evaluated", 0) or 0)
        proposals_created = int(evaluation.get("proposals_created", 0) or 0)

        if sample_size <= 0:
            if zero_decision_reason in {
                "insufficient_crypto_history",
                "insufficient_history",
                "insufficient_market_history",
                "no_bars_for_timeframe",
                "no_symbols_available",
            }:
                reasons.append("insufficient_data_coverage")
            elif candidates_evaluated <= 0:
                reasons.append("no_candidates_evaluated")
            elif proposals_created <= 0:
                reasons.append("no_trades_generated")
            else:
                reasons.append("no_usable_replay_decisions")
            if str(signal_funnel.get("first_zero_stage", "") or "") == "reclaim_condition":
                reasons.append("reclaim_condition_zero_stage")
        if 0 < sample_size < min_proposals:
            reasons.append("sample_size_too_small")
        if net_return < min_net_return:
            reasons.append("net_return_below_threshold")
        if win_rate < min_win_rate:
            reasons.append("win_rate_below_threshold")
        if drawdown is not None and float(drawdown or 0.0) > max(0.0, abs(float(net_return or 0.0))):
            reasons.append("max_drawdown_too_high")
        if stop_hits > target_hits and stop_hits >= max(2, time_exits):
            reasons.append("too_many_stop_hits")
        if time_exits > max(target_hits, stop_hits) and time_exits >= 2:
            reasons.append("too_many_time_exits")
        if sample_size > 0 and len(symbols_with_decisions) <= 1:
            reasons.append("concentration_fragility")
        if not bool(evaluation.get("beats_thresholds")):
            reasons.append("score_below_threshold")
        return reasons or ["failed_unknown_reason"]

    def plan_next_variant_research(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
        max_new_variants: int = 2,
    ) -> dict[str, Any]:
        definitions = list(
            self.usage_ledger.list_strategy_variant_definitions(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
        )
        evaluations = list(
            self.usage_ledger.list_strategy_variant_evaluations(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
                limit=500,
            )
        )
        latest_by_variant: dict[str, dict[str, Any]] = {}
        for row in evaluations:
            variant_id = str(row.get("variant_id", "") or "")
            if variant_id and variant_id not in latest_by_variant:
                latest_by_variant[variant_id] = row

        near_miss_by_variant = {
            str(row.get("variant_id", "") or ""): self._near_miss_metadata_from_definition(row)
            for row in definitions
        }
        near_miss_by_variant = {
            variant_id: metadata
            for variant_id, metadata in near_miss_by_variant.items()
            if variant_id and metadata
        }
        unevaluated = [
            row for row in definitions
            if str(row.get("variant_id", "") or "") not in latest_by_variant
            and str(row.get("variant_id", "") or "") not in near_miss_by_variant
        ]
        if unevaluated:
            selected = [
                self._variant_reference(row=row, created=False, selection_reason="persisted_variant_pending_evaluation")
                for row in unevaluated[: max(1, max_new_variants)]
            ]
            return {
                "best_failed_variant": "",
                "best_failed_variant_failure_reasons": [],
                "next_variants_selected_or_created": selected,
                "next_automatic_research_action": "evaluate_pending_persisted_variants",
            }

        failed_candidates: list[tuple[dict[str, Any], dict[str, Any], list[str]]] = []
        for row in definitions:
            variant_id = str(row.get("variant_id", "") or "")
            evaluation = latest_by_variant.get(variant_id, {})
            near_miss_metadata = near_miss_by_variant.get(variant_id, {})
            if near_miss_metadata and not evaluation:
                evaluation = self._synthetic_near_miss_evaluation(
                    row=row,
                    metadata=near_miss_metadata,
                )
            if not evaluation or bool(evaluation.get("beats_thresholds")):
                continue
            failure_reasons = self.explain_variant_failure(evaluation)
            if near_miss_metadata and "win_rate_below_threshold" not in failure_reasons:
                failure_reasons.append("win_rate_below_threshold")
            failed_candidates.append((row, evaluation, failure_reasons))
        if not failed_candidates:
            return {
                "best_failed_variant": "",
                "best_failed_variant_failure_reasons": [],
                "next_variants_selected_or_created": [],
                "next_automatic_research_action": "move_to_another_strategy_profile_timeframe",
            }

        best_definition, best_evaluation, failure_reasons = max(
            failed_candidates,
            key=lambda item: (
                float(item[1].get("net_return_after_costs", 0.0) or 0.0),
                float(item[1].get("win_rate", 0.0) or 0.0),
                int(item[1].get("sample_size", 0) or 0),
            ),
        )
        created_rows = self._create_follow_on_variants(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            parent_definition=best_definition,
            failure_reasons=failure_reasons,
            max_new_variants=max_new_variants,
        )
        next_action = self._next_action_for_failure_reasons(
            failure_reasons=failure_reasons,
            created_count=len(created_rows),
        )
        return {
            "best_failed_variant": self._variant_reference(row=best_definition, created=False, selection_reason="best_failed_variant"),
            "best_failed_variant_failure_reasons": failure_reasons,
            "next_variants_selected_or_created": created_rows,
            "next_automatic_research_action": next_action,
        }

    def _near_miss_metadata_from_definition(self, row: dict[str, Any]) -> dict[str, Any]:
        params = dict(row.get("params_json", {}) or {})
        metadata = dict(params.get(_GENERATED_CANDIDATE_METADATA_KEY, {}) or {})
        notes = self._variant_definition_notes_payload(row.get("notes"))
        merged = {**metadata, **{key: value for key, value in notes.items() if value not in (None, "")}}
        if any(
            str(merged.get(key, "") or "") == _NEAR_MISS_RESEARCH_CANDIDATE_STATUS
            for key in ("status", "lifecycle_status", "research_status", "evaluation_status", "classification")
        ):
            return merged
        return {}

    def _synthetic_near_miss_evaluation(
        self,
        *,
        row: dict[str, Any],
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        diagnostics = dict(metadata.get("near_miss_diagnostics", {}) or metadata.get("preflight_diagnostics", {}) or {})
        sample_size = int(metadata.get("sample_size", diagnostics.get("sample_size", 0)) or 0)
        net_return = float(
            metadata.get("net_return_after_costs", diagnostics.get("net_return_after_costs", 0.0))
            or 0.0
        )
        win_rate = float(metadata.get("win_rate", diagnostics.get("win_rate", 0.0)) or 0.0)
        return {
            "variant_id": str(row.get("variant_id", "") or metadata.get("candidate_id", "") or ""),
            "base_strategy_id": str(row.get("base_strategy_id", "") or ""),
            "profile_id": str(row.get("profile_id", "") or ""),
            "timeframe": str(row.get("timeframe", "") or ""),
            "sample_size": sample_size,
            "net_return_after_costs": net_return,
            "win_rate": win_rate,
            "drawdown": None,
            "beats_baseline": False,
            "beats_thresholds": False,
            "recommended_status": _NEAR_MISS_RESEARCH_CANDIDATE_STATUS,
            "raw_json": {
                "diagnostics": {
                    "near_miss_research_candidate": True,
                    "near_miss_diagnostics": diagnostics,
                    "promotion_policy_state": "unchanged",
                    "paper_trading_allowed": "no",
                }
            },
        }

    def _resolve_profile(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> StrategyProfile:
        direct = self._resolve_registry_profile(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
        )
        if direct is not None:
            return direct
        generated = self._resolve_generated_candidate_profile(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        if generated is not None:
            return generated
        raise ValueError(f"Unsupported strategy/profile: {base_strategy_id}/{profile_id}")

    def _resolve_registry_profile(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
    ) -> StrategyProfile | None:
        for strategy in build_strategy_registry():
            for profile in strategy.build_profiles(self.config):
                if profile.profile_id != profile_id:
                    continue
                if profile.strategy_id == base_strategy_id:
                    return profile
                if str(profile.family or "") == base_strategy_id:
                    return profile
                if profile.strategy_id.startswith(f"{base_strategy_id}."):
                    return profile
        return None

    def _resolve_generated_candidate_profile(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> StrategyProfile | None:
        if not hasattr(self.usage_ledger, "list_strategy_variant_definitions"):
            return None
        definitions = list(
            self.usage_ledger.list_strategy_variant_definitions(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
        )
        for definition in reversed(definitions):
            params = dict(definition.get("params_json", {}) or {})
            metadata = dict(params.get(_GENERATED_CANDIDATE_METADATA_KEY, {}) or {})
            source_profile_id = str(metadata.get("source_profile_id", "") or "")
            if not source_profile_id:
                continue
            baseline = self._resolve_registry_profile(
                base_strategy_id=base_strategy_id,
                profile_id=source_profile_id,
            )
            if baseline is None:
                continue
            generated_params = {
                key: value
                for key, value in params.items()
                if key != _GENERATED_CANDIDATE_METADATA_KEY
            }
            return replace(
                baseline,
                profile_id=profile_id,
                label=str(metadata.get("label", "") or f"{baseline.label} ({profile_id})"),
                holding_window_minutes=int(
                    generated_params.get("holding_window_minutes", baseline.holding_window_minutes)
                    or baseline.holding_window_minutes
                ),
                stop_loss_pct=float(generated_params.get("stop_loss_pct", baseline.stop_loss_pct) or baseline.stop_loss_pct),
                target_multiple=float(generated_params.get("target_multiple", baseline.target_multiple) or baseline.target_multiple),
                min_signal_score=float(generated_params.get("min_signal_score", baseline.min_signal_score) or baseline.min_signal_score),
                parameters=generated_params,
            )
        return None

    def _generated_candidate_id(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> str:
        if not hasattr(self.usage_ledger, "list_strategy_variant_definitions"):
            return ""
        definitions = list(
            self.usage_ledger.list_strategy_variant_definitions(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
        )
        for definition in reversed(definitions):
            params = dict(definition.get("params_json", {}) or {})
            metadata = dict(params.get(_GENERATED_CANDIDATE_METADATA_KEY, {}) or {})
            if metadata:
                return str(definition.get("variant_id", "") or "")
        return ""

    def _ensure_variants(
        self,
        *,
        profile: StrategyProfile,
        persisted_base_strategy_id: str | None = None,
        timeframe: str,
        created_at: datetime,
        created_by: str,
    ) -> list[dict[str, Any]]:
        baseline_params = self._variant_params_from_profile(profile)
        baseline = self.usage_ledger.ensure_strategy_variant_definition(
            variant_id=self._build_variant_id(
                base_strategy_id=persisted_base_strategy_id or profile.strategy_id,
                profile_id=profile.profile_id,
                timeframe=timeframe,
                params=baseline_params,
            ),
            base_strategy_id=persisted_base_strategy_id or profile.strategy_id,
            profile_id=profile.profile_id,
            timeframe=timeframe,
            params=baseline_params,
            created_at=created_at,
            created_by=created_by,
            generation_reason="baseline_profile",
            evaluation_status="pending",
        )
        variants = [baseline]
        seen_hashes = {self._params_hash(baseline["params_json"])}
        variant_specs = self._variant_specs_for_profile(profile)
        for reason, overrides in variant_specs:
            params = {**baseline_params, **overrides}
            params_hash = self._params_hash(params)
            if params_hash in seen_hashes:
                continue
            seen_hashes.add(params_hash)
            variants.append(
                self.usage_ledger.ensure_strategy_variant_definition(
                    variant_id=self._build_variant_id(
                        base_strategy_id=persisted_base_strategy_id or profile.strategy_id,
                        profile_id=profile.profile_id,
                        timeframe=timeframe,
                        params=params,
                    ),
                    base_strategy_id=persisted_base_strategy_id or profile.strategy_id,
                    profile_id=profile.profile_id,
                    timeframe=timeframe,
                    params=params,
                    created_at=created_at,
                    created_by=created_by,
                    generation_reason=reason,
                    parent_variant_id=baseline["variant_id"],
                    evaluation_status="pending",
                )
            )
        persisted_definitions = []
        if hasattr(self.usage_ledger, "list_strategy_variant_definitions"):
            persisted_definitions = list(
                self.usage_ledger.list_strategy_variant_definitions(
                    base_strategy_id=persisted_base_strategy_id or profile.strategy_id,
                    profile_id=profile.profile_id,
                    timeframe=timeframe,
                )
            )
        for definition in persisted_definitions:
            params_hash = self._params_hash(dict(definition.get("params_json", {}) or {}))
            if params_hash in seen_hashes:
                continue
            seen_hashes.add(params_hash)
            variants.append(definition)
        return variants

    def _prioritize_variants_for_evaluation(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
        baseline_variant_id: str,
        variants: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        evaluations = list(
            self.usage_ledger.list_strategy_variant_evaluations(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
                limit=500,
            )
        )
        latest_by_variant: dict[str, dict[str, Any]] = {}
        for row in evaluations:
            variant_id = str(row.get("variant_id", "") or "")
            if variant_id and variant_id not in latest_by_variant:
                latest_by_variant[variant_id] = row
        baseline = next(
            (item for item in variants if str(item.get("variant_id", "") or "") == baseline_variant_id),
            None,
        )
        challengers = [
            item for item in variants
            if str(item.get("variant_id", "") or "") != baseline_variant_id
        ]

        def _sort_key(item: dict[str, Any]) -> tuple[int, float, str]:
            variant_id = str(item.get("variant_id", "") or "")
            created_at = item.get("created_at")
            created_ts = created_at.timestamp() if isinstance(created_at, datetime) else 0.0
            return (
                0 if variant_id not in latest_by_variant else 1,
                -created_ts,
                variant_id,
            )

        ordered = sorted(challengers, key=_sort_key)
        if baseline is None:
            return ordered
        return [baseline, *ordered]

    def _evaluate_variant(
        self,
        *,
        profile: StrategyProfile,
        variant: dict[str, Any],
        persisted_base_strategy_id: str | None = None,
        timeframe: str,
        replay_id: str,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        runtime_deadline: float | None = None,
        bounded_diagnosis: bool = False,
        history_cache: dict[tuple[Any, ...], dict[str, Any]] | None = None,
        max_symbols: int | None = None,
        skip_coverage_scan: bool = False,
        force_full_history_replay: bool = False,
        max_replay_timestamps: int | None = None,
        generated_replay_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        collected = self.collect_variant_outcomes(
            profile=profile,
            variant=variant,
            timeframe=timeframe,
            replay_id=replay_id,
            start_at=start_at,
            end_at=end_at,
            runtime_deadline=runtime_deadline,
            bounded_diagnosis=bounded_diagnosis,
            history_cache=history_cache,
            max_symbols=max_symbols,
            skip_coverage_scan=skip_coverage_scan,
            force_full_history_replay=force_full_history_replay,
            max_replay_timestamps=max_replay_timestamps,
            generated_replay_context=generated_replay_context,
        )
        outcomes = list(collected["outcomes"])
        diagnostics = dict(collected["diagnostics"])
        candidates_evaluated = int(collected["candidates_evaluated"])
        proposals_count = int(collected["proposals_count"])
        symbols_tested = set(collected["symbols_tested"])
        gross_returns = [float(item.get("gross_realized_return_pct", 0.0) or 0.0) for item in outcomes]
        net_returns = [float(item.get("realized_return_pct", 0.0) or 0.0) for item in outcomes]
        winners = [value for value in net_returns if value > 0]
        losers = [value for value in net_returns if value < 0]
        fixed_costs = [float(item.get("fixed_friction_return_pct", 0.0) or 0.0) for item in outcomes]
        spread_costs = [
            float(item.get("execution_spread_bps", 0.0) or 0.0) / 100.0
            for item in outcomes
        ]
        slippage_costs = [
            (
                float(item.get("entry_slippage_bps", 0.0) or 0.0)
                + float(item.get("exit_slippage_bps", 0.0) or 0.0)
            )
            / 100.0
            for item in outcomes
        ]
        return {
            "raw": {
                "variant_id": variant["variant_id"],
                "generation_reason": str(variant.get("generation_reason", "") or ""),
                "params_json": dict(variant.get("params_json", {}) or {}),
                "sample_size": len(outcomes),
                "symbols_tested": sorted(symbols_tested),
                "candidates_evaluated": candidates_evaluated,
                "proposals_created": proposals_count,
                "gross_positive_net_negative_count": int(
                    sum(
                        1
                        for item in outcomes
                        if float(item.get("gross_realized_return_pct", 0.0) or 0.0) > 0
                        and float(item.get("realized_return_pct", 0.0) or 0.0) < 0
                    )
                ),
                "average_winner": round(self._mean(winners), 6) if winners else 0.0,
                "average_loser": round(self._mean(losers), 6) if losers else 0.0,
                "target_hit_count": int(sum(1 for item in outcomes if str(item.get("outcome_status", "")) == "target_hit")),
                "stop_hit_count": int(sum(1 for item in outcomes if str(item.get("outcome_status", "")) == "stop_hit")),
                "time_exit_count": int(sum(1 for item in outcomes if str(item.get("outcome_status", "")) == "time_exit")),
                "diagnostics": diagnostics,
            },
            "variant_id": variant["variant_id"],
            "base_strategy_id": persisted_base_strategy_id or profile.strategy_id,
            "profile_id": profile.profile_id,
            "timeframe": timeframe,
            "replay_id": replay_id,
            "dataset_id": str(diagnostics.get("dataset_id", "") or self._dataset_id(profile=profile, timeframe=timeframe)),
            "asset_class": str(profile.asset_classes[0] if profile.asset_classes else "unknown"),
            "symbols_tested": sorted(symbols_tested),
            "sample_size": len(outcomes),
            "gross_return": round(self._mean(gross_returns), 6),
            "net_return_after_costs": round(self._mean(net_returns), 6),
            "fees_cost": round(self._mean(fixed_costs), 6),
            "spread_cost": round(self._mean(spread_costs), 6),
            "slippage_cost": round(self._mean(slippage_costs), 6),
            "win_rate": round(self._win_rate(outcomes), 6),
            "drawdown": round(self._mean([abs(float(item.get("max_adverse_excursion_pct", 0.0) or 0.0)) for item in outcomes]), 6) if outcomes else None,
            "gross_positive_net_negative_count": int(
                sum(
                    1
                    for item in outcomes
                    if float(item.get("gross_realized_return_pct", 0.0) or 0.0) > 0
                    and float(item.get("realized_return_pct", 0.0) or 0.0) < 0
                )
            ),
            "average_winner": round(self._mean(winners), 6) if winners else 0.0,
            "average_loser": round(self._mean(losers), 6) if losers else 0.0,
            "target_hit_count": int(sum(1 for item in outcomes if str(item.get("outcome_status", "")) == "target_hit")),
            "stop_hit_count": int(sum(1 for item in outcomes if str(item.get("outcome_status", "")) == "stop_hit")),
            "time_exit_count": int(sum(1 for item in outcomes if str(item.get("outcome_status", "")) == "time_exit")),
            "candidates_evaluated": candidates_evaluated,
            "proposals_created": proposals_count,
            "evaluated_at": datetime.now().astimezone(),
        }

    def collect_variant_outcomes(
        self,
        *,
        profile: StrategyProfile,
        variant: dict[str, Any],
        timeframe: str,
        replay_id: str,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        symbols: list[str] | None = None,
        runtime_deadline: float | None = None,
        bounded_diagnosis: bool = False,
        history_cache: dict[tuple[Any, ...], dict[str, Any]] | None = None,
        max_symbols: int | None = None,
        skip_coverage_scan: bool = False,
        force_full_history_replay: bool = False,
        max_replay_timestamps: int | None = None,
        generated_replay_context: dict[str, Any] | None = None,
        exit_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        history = self._load_variant_history(
            profile=profile,
            timeframe=timeframe,
            start_at=start_at,
            end_at=end_at,
            symbols=symbols,
            runtime_deadline=runtime_deadline,
            bounded_diagnosis=bounded_diagnosis,
            history_cache=history_cache,
            max_symbols=max_symbols,
            skip_coverage_scan=skip_coverage_scan,
            force_full_history_replay=force_full_history_replay,
            max_replay_timestamps=max_replay_timestamps,
        )
        if history.get("runtime_blocked"):
            data_adequacy = self._build_data_adequacy(
                profile=profile,
                timeframe=timeframe,
                history=history,
                generated_signal_count=0,
                generated_proposal_count=0,
                usable_decision_count=0,
            )
            diagnostics = {
                "params_hash": self._params_hash(dict(variant.get("params_json", {}) or {})),
                "dataset_id": str(history.get("dataset_id", "") or self._dataset_id(profile=profile, timeframe=timeframe)),
                "generated_signal_count": 0,
                "generated_proposal_count": 0,
                "usable_decision_count": 0,
                "rejected_by_param_filter_count": 0,
                "symbols_with_decisions": [],
                "first_decision_fingerprint": "",
                "decision_set_hash": "",
                "runtime_blocked": True,
                "runtime_blocker": str(history.get("runtime_blocker", "") or ""),
                "data_adequacy": data_adequacy,
                "coverage_status": "coverage_unproven",
                "needs_replay_after_dataset_precompute": "yes",
            }
            diagnostics["replay_coverage"] = self._build_replay_coverage_diagnostics(
                variant=variant,
                profile=profile,
                timeframe=timeframe,
                history=history,
                diagnostics=diagnostics,
                outcomes_recorded=0,
                generated_replay_context=generated_replay_context or {},
            )
            diagnostics["zero_outcome_reason"] = diagnostics["replay_coverage"]["zero_outcome_reason"]
            diagnostics["full_available_history_used"] = diagnostics["replay_coverage"]["full_available_history_used"]
            diagnostics["full_available_history_reason"] = diagnostics["replay_coverage"]["if_no_exact_reason"]
            return {
                "outcomes": [],
                "proposal_rows": [],
                "candidates_evaluated": 0,
                "proposals_count": 0,
                "symbols_tested": [],
                "diagnostics": diagnostics,
            }
        strategy = self._strategy_for_profile(profile)
        proposals_count = 0
        signal_count = 0
        outcomes: list[dict[str, Any]] = []
        symbols_tested: set[str] = set()
        candidates_evaluated = 0
        observed_candidate_count = 0
        rejected_by_param_filter_count = 0
        strategy_rejections: list[dict[str, Any]] = []
        previous_by_symbol: dict[tuple[str, str], dict[str, Any]] = {}
        recent_proposal_times: dict[tuple[str, str, str], datetime] = {}
        decision_fingerprints: list[str] = []
        proposal_rows: list[dict[str, Any]] = []
        required_fields = self._required_fields_for_profile(profile)
        feature_parity = self._empty_feature_parity_check(
            profile=profile,
            timeframe=timeframe,
            required_fields=required_fields,
        )
        signal_funnel = self._empty_signal_funnel(bars_loaded=int(history.get("total_bars", 0) or 0))
        feature_availability = self._empty_feature_availability()
        missing_required_fields: set[str] = set()
        missing_future_bars_count = 0
        runtime_entry_cutoff_skip_count = 0

        for replay_timestamp in history["eligible_timestamps"]:
            current_rows = list(history["grouped_by_timestamp"].get(replay_timestamp, []))
            if not current_rows:
                continue
            ranked = rank_candidates(
                current_rows=current_rows,
                previous_by_symbol=previous_by_symbol,
                target_count=self.config.discovery_target_count,
            )
            candidate_dicts = [item.as_dict() for item in ranked]
            for row in current_rows:
                previous_by_symbol[(str(row["source"]), str(row["symbol"]))] = row
            if not candidate_dicts:
                continue
            enriched_candidates = _enrich_replay_candidates_with_technicals(
                candidates=candidate_dicts,
                bars_by_symbol=history["bars_by_symbol"],
                timestamps_by_symbol=history["timestamps_by_symbol"],
                replay_timestamp=replay_timestamp,
                lookback_periods=20,
            )
            enriched_candidates = self._add_next_bar_replay_context(
                candidates=enriched_candidates,
                bars_by_symbol=history["bars_by_symbol"],
                timestamps_by_symbol=history["timestamps_by_symbol"],
                replay_timestamp=replay_timestamp,
            )
            observed_candidate_count += len(enriched_candidates)
            self._update_feature_observability(
                feature_availability=feature_availability,
                missing_required_fields=missing_required_fields,
                required_fields=required_fields,
                candidates=enriched_candidates,
            )
            self._update_feature_parity_check(
                feature_parity=feature_parity,
                required_fields=required_fields,
                candidates=enriched_candidates,
            )
            self._update_liquidation_wick_signal_funnel(
                profile=profile,
                signal_funnel=signal_funnel,
                candidates=enriched_candidates,
            )
            candidates_evaluated += len(enriched_candidates)
            signal_dicts = [
                item.as_dict(
                    tick_id=_replay_tick_id(
                        timeframe=_safe_slug(timeframe),
                        replay_timestamp=replay_timestamp,
                    )
                )
                for item in strategy.evaluate_profile(
                    profile=profile,
                    candidates=enriched_candidates,
                    market_context={
                        "market_gate": {"can_scan": True, "reason": "historical_replay"},
                        "account_equity": 100000.0,
                        "replay_timeframe": timeframe,
                        "strategy_rejections": strategy_rejections,
                    },
                )
                if int(item.holding_window_minutes) >= _timeframe_to_minutes(timeframe)
            ]
            signal_count += len(signal_dicts)
            rejected_by_param_filter_count += max(0, len(enriched_candidates) - len(signal_dicts))
            if not signal_dicts:
                continue
            proposals = build_shadow_proposals(
                tick_id=f"{replay_id}:{variant['variant_id']}",
                proposed_at=replay_timestamp,
                strategy_signals=signal_dicts,
                recent_strategy_keys=_recent_strategy_keys(
                    recent_proposal_times=recent_proposal_times,
                    as_of=replay_timestamp,
                    cooldown_minutes=self.config.shadow_proposal_cooldown_minutes,
                ),
                proposal_limit=self.config.shadow_proposal_limit,
                min_signal_score=self.config.shadow_min_opportunity_score,
                checkpoint_windows=history["supported_windows"],
            )
            if not proposals:
                continue
            candidate_context_by_key = {
                (str(item.get("source", "")), str(item.get("symbol", "")).upper()): item
                for item in enriched_candidates
            }
            for proposal in proposals:
                proposals_count += 1
                symbols_tested.add(str(proposal.get("symbol", "")).upper())
                decision_fingerprint = self._decision_fingerprint(proposal=proposal)
                decision_fingerprints.append(decision_fingerprint)
                proposal_rows.append(dict(proposal))
                recent_proposal_times[
                    (
                        str(proposal.get("strategy_id", "")),
                        str(proposal.get("source", "")),
                        str(proposal.get("symbol", "")),
                    )
                ] = replay_timestamp
                context = candidate_context_by_key.get(
                    (str(proposal.get("source", "")), str(proposal.get("symbol", "")).upper()),
                    {},
                )
                trade_count = self._to_int(context.get("trade_count"))
                volume = self._to_int(context.get("volume"))
                volume_gbp = self._to_float(context.get("volume_gbp"))
                if volume_gbp is None:
                    close_price_gbp = self._to_float(context.get("close_price_gbp"))
                    if close_price_gbp is not None and volume is not None:
                        volume_gbp = close_price_gbp * volume
                proposal["movement_pct"] = self._to_float(context.get("movement_pct"))
                proposal["trade_count"] = trade_count
                proposal["volume"] = volume
                proposal["volume_gbp"] = volume_gbp
                proposal["liquidity_score"] = liquidity_component(volume=volume, trade_count=trade_count)
                symbol_key = (str(proposal["source"]), str(proposal["symbol"]))
                symbol_history = list(history["bars_by_symbol"].get(symbol_key, []))
                symbol_timestamps = list(history["timestamps_by_symbol"].get(symbol_key, []))
                if not symbol_history or not symbol_timestamps:
                    continue
                future_index = bisect_left(symbol_timestamps, replay_timestamp)
                future_bars = symbol_history[future_index:]
                if not future_bars:
                    missing_future_bars_count += 1
                    continue
                if exit_policy:
                    if self._policy_entry_cutoff_active(
                        proposed_at=replay_timestamp,
                        future_bars=future_bars,
                        exit_policy=exit_policy,
                    ):
                        runtime_entry_cutoff_skip_count += 1
                        continue
                    outcome = self._evaluate_policy_exit_outcome(
                        proposal=proposal,
                        future_bars=future_bars,
                        timeframe=timeframe,
                        exit_policy=exit_policy,
                    )
                    if outcome is not None:
                        enriched_outcome = dict(outcome)
                        enriched_outcome["proposal_context"] = dict(proposal)
                        enriched_outcome["replay_timestamp"] = replay_timestamp.isoformat()
                        enriched_outcome["replay_exit_policy"] = dict(exit_policy)
                        outcomes.append(enriched_outcome)
                    else:
                        missing_future_bars_count += 1
                    continue

                for checkpoint in proposal.get("checkpoint_windows", []):
                    if int(checkpoint.get("checkpoint_minutes", 0) or 0) != int(profile.holding_window_minutes):
                        continue
                    due_at = datetime.fromisoformat(str(checkpoint["due_at"]))
                    outcome = evaluate_shadow_checkpoint(
                        checkpoint={
                            "proposal_id": proposal["proposal_id"],
                            "checkpoint_code": checkpoint["checkpoint_code"],
                            "checkpoint_minutes": checkpoint["checkpoint_minutes"],
                            "due_at": checkpoint["due_at"],
                            "proposed_at": proposal["proposed_at"],
                            "source": proposal["source"],
                            "symbol": proposal["symbol"],
                            "asset_class": proposal["asset_class"],
                            "entry_price": proposal["entry_price"],
                            "entry_price_gbp": proposal.get("entry_price_gbp"),
                            "stop_loss_price": proposal["stop_loss_price"],
                            "target_price": proposal["target_price"],
                            "environment": "paper",
                            "mode": "shadow",
                            "source_environment": "backtest",
                            "data_provider": "historical_store",
                            "execution_provider": "simulator",
                            "risk_pct": proposal.get("risk_pct", 0),
                            "holding_window_code": proposal["holding_window_code"],
                            "holding_window_minutes": proposal["holding_window_minutes"],
                            "break_even_trigger_price": proposal.get("break_even_trigger_price"),
                            "trailing_stop_mode": proposal.get("trailing_stop_mode"),
                            "raw_json": proposal,
                        },
                        bars=future_bars,
                        as_of=due_at + timedelta(minutes=_timeframe_to_minutes(timeframe)),
                        execution_spread_bps=self.config.shadow_execution_spread_bps,
                        entry_slippage_bps=self.config.shadow_entry_slippage_bps,
                        exit_slippage_bps=self.config.shadow_exit_slippage_bps,
                        fixed_round_trip_cost_usd=self.config.shadow_fixed_round_trip_cost_usd,
                        reference_notional_usd=self.config.paper_execution_default_notional_usd,
                        profit_target_ladder_pct=self.config.shadow_profit_target_ladder_pct,
                    )
                    if outcome is not None:
                        enriched_outcome = dict(outcome)
                        enriched_outcome["proposal_context"] = dict(proposal)
                        enriched_outcome["replay_timestamp"] = replay_timestamp.isoformat()
                        outcomes.append(enriched_outcome)
                    else:
                        missing_future_bars_count += 1

        bars_available_per_symbol = self._bars_available_per_symbol(
            history=history,
            requested_symbols=list(history.get("requested_symbols", []) or []),
        )
        rejection_reason_by_symbol = self._rejection_reason_by_symbol(strategy_rejections)
        finalized_feature_parity = self._finalize_feature_parity_check(
            feature_parity=feature_parity,
            observed_candidate_count=observed_candidate_count,
            generated_signal_count=signal_count,
        )
        feature_availability = dict(finalized_feature_parity.get("feature_availability", {}) or feature_availability)
        missing_required_fields = set(finalized_feature_parity.get("missing_features", []) or [])
        signal_funnel["final_replay_candidates"] = int(signal_count or 0)
        signal_funnel["first_zero_stage"] = self._first_zero_signal_funnel_stage(signal_funnel)
        signal_funnel["specific_blocker"] = self._specific_zero_stage_blocker(signal_funnel)
        signal_funnel["initial_condition_distribution"] = self._summarize_initial_condition_distribution(
            list(signal_funnel.pop("_initial_condition_values", []) or [])
        )
        eligible_symbols_after_filters = len(
            [
                symbol
                for symbol, stats in bars_available_per_symbol.items()
                if int(stats.get("bars_in_replay_window", 0) or 0) > 0
            ]
        )
        diagnostics = {
            "params_hash": self._params_hash(dict(variant.get("params_json", {}) or {})),
            "dataset_id": str(history.get("dataset_id", "") or self._dataset_id(profile=profile, timeframe=timeframe)),
            "generated_signal_count": signal_count,
            "generated_proposal_count": proposals_count,
            "usable_decision_count": len(outcomes),
            "rejected_by_param_filter_count": rejected_by_param_filter_count,
            "symbols_with_decisions": sorted(symbols_tested),
            "first_decision_fingerprint": decision_fingerprints[0] if decision_fingerprints else "",
            "decision_set_hash": self._decision_set_hash(decision_fingerprints),
            "bars_loaded": int(history.get("total_bars", 0) or 0),
            "requested_symbols": list(history.get("requested_symbols", []) or []),
            "stored_symbols_seen": list(history.get("symbols_covered", []) or []),
            "bars_symbols_seen": len(list(history.get("symbols_covered", []) or [])),
            "normalized_symbol_mapping": list(history.get("requested_symbol_mapping", []) or []),
            "source_filters": list(history.get("source_filters", []) or []),
            "asset_class_filter": str(history.get("asset_class_filter", "") or ""),
            "timeframe_filter": str(history.get("timeframe_filter", "") or timeframe),
            "replay_window_start": self._iso_or_none(history.get("requested_start_at")),
            "replay_window_end": self._iso_or_none(history.get("requested_end_at")),
            "effective_window_end": self._iso_or_none(history.get("effective_end_at")),
            "warmup_bars_required": 20,
            "lookahead_minutes": int(history.get("lookahead_minutes", 0) or 0),
            "configured_max_bars_per_symbol": int(history.get("configured_max_bars_per_symbol", 0) or 0),
            "required_bars_per_symbol": int(history.get("required_bars_per_symbol", 0) or 0),
            "effective_max_bars_per_symbol": int(history.get("effective_max_bars_per_symbol", 0) or 0),
            "bars_available_per_symbol": bars_available_per_symbol,
            "per_symbol_rejection_reason": rejection_reason_by_symbol,
            "symbols_requested_count": len(list(history.get("requested_symbols", []) or [])),
            "eligible_replay_timestamps_count": len(list(history.get("eligible_timestamps", []) or [])),
            "eligible_symbols_after_filters": eligible_symbols_after_filters,
            "observed_candidate_count": observed_candidate_count,
            "feature_availability": feature_availability,
            "missing_required_fields": sorted(missing_required_fields),
            "feature_parity_check": finalized_feature_parity,
            "signal_funnel": signal_funnel,
            "missing_future_bars_count": missing_future_bars_count,
            "runtime_entry_cutoff_skip_count": runtime_entry_cutoff_skip_count,
        }
        diagnostics["data_adequacy"] = self._build_data_adequacy(
            profile=profile,
            timeframe=timeframe,
            history=history,
            generated_signal_count=signal_count,
            generated_proposal_count=proposals_count,
            usable_decision_count=len(outcomes),
        )
        if missing_required_fields and int(len(outcomes) or 0) <= 0:
            diagnostics["data_adequacy"]["zero_decision_reason"] = "missing_required_replay_features"
        if self._is_generated_replay_context(
            variant=variant,
            generated_replay_context=generated_replay_context or {},
        ):
            diagnostics["replay_coverage"] = self._build_replay_coverage_diagnostics(
                variant=variant,
                profile=profile,
                timeframe=timeframe,
                history=history,
                diagnostics=diagnostics,
                outcomes_recorded=len(outcomes),
                generated_replay_context=generated_replay_context or {},
            )
            diagnostics["zero_outcome_reason"] = diagnostics["replay_coverage"]["zero_outcome_reason"]
            diagnostics["full_available_history_used"] = diagnostics["replay_coverage"]["full_available_history_used"]
            diagnostics["full_available_history_reason"] = diagnostics["replay_coverage"]["if_no_exact_reason"]
        return {
            "outcomes": outcomes,
            "proposal_rows": proposal_rows,
            "candidates_evaluated": candidates_evaluated,
            "proposals_count": proposals_count,
            "symbols_tested": sorted(symbols_tested),
            "diagnostics": diagnostics,
        }

    def _evaluate_policy_exit_outcome(
        self,
        *,
        proposal: dict[str, Any],
        future_bars: list[dict[str, Any]],
        timeframe: str,
        exit_policy: dict[str, Any],
    ) -> dict[str, Any] | None:
        proposed_at = self._to_datetime(proposal.get("proposed_at"))
        entry_price = self._to_float(proposal.get("entry_price"))
        if proposed_at is None or entry_price is None or entry_price <= 0:
            return None

        stop_loss_pct = self._to_float(exit_policy.get("stop_loss_pct"))
        stop_loss_price = (
            round(entry_price * (1.0 - stop_loss_pct), 8)
            if stop_loss_pct is not None and stop_loss_pct > 0
            else self._to_float(proposal.get("stop_loss_price"))
        )
        target_pct = self._to_float(exit_policy.get("target_pct"))
        if target_pct is None:
            target_pct = self._to_float(exit_policy.get("profit_capture_pct"))
        target_price = (
            round(entry_price * (1.0 + target_pct), 8)
            if target_pct is not None and target_pct > 0
            else self._to_float(proposal.get("target_price"))
        )
        holding_window_minutes = int(
            exit_policy.get("holding_window_minutes")
            or exit_policy.get("max_hold_window_minutes")
            or proposal.get("holding_window_minutes")
            or 0
        )
        max_hold_window_minutes = int(
            exit_policy.get("max_hold_window_minutes")
            or holding_window_minutes
            or 0
        )
        if max_hold_window_minutes <= 0:
            return None
        managed_exit_policy = str(exit_policy.get("managed_exit_policy", "") or "time_exit")
        profit_exit_window_minutes = int(exit_policy.get("profit_exit_window_minutes", 0) or 0)

        if managed_exit_policy == "profit_after_1h_else_1d" and profit_exit_window_minutes > 0:
            early = self._evaluate_policy_checkpoint(
                proposal=proposal,
                future_bars=future_bars,
                timeframe=timeframe,
                proposed_at=proposed_at,
                stop_loss_price=stop_loss_price,
                target_price=target_price,
                due_minutes=self._policy_due_minutes(
                    proposed_at=proposed_at,
                    future_bars=future_bars,
                    requested_due_minutes=profit_exit_window_minutes,
                    exit_policy=exit_policy,
                ),
            )
            if early is None:
                return None
            if str(early.get("outcome_status", "")) != "time_exit":
                early["runtime_exit_policy"] = managed_exit_policy
                return early
            if float(early.get("gross_realized_return_pct", 0.0) or 0.0) > 0:
                early["outcome_status"] = "time_exit"
                early["runtime_exit_reason"] = "profit_after_one_hour"
                early["runtime_exit_policy"] = managed_exit_policy
                early["notes"] = "profit_after_one_hour"
                return early
            late = self._evaluate_policy_checkpoint(
                proposal=proposal,
                future_bars=future_bars,
                timeframe=timeframe,
                proposed_at=proposed_at,
                stop_loss_price=stop_loss_price,
                target_price=target_price,
                due_minutes=self._policy_due_minutes(
                    proposed_at=proposed_at,
                    future_bars=future_bars,
                    requested_due_minutes=max_hold_window_minutes,
                    exit_policy=exit_policy,
                ),
            )
            if late is not None:
                late["runtime_exit_policy"] = managed_exit_policy
                if str(late.get("outcome_status", "")) == "time_exit":
                    late["runtime_exit_reason"] = "max_holding_window_elapsed"
            return late

        return self._evaluate_policy_checkpoint(
            proposal=proposal,
            future_bars=future_bars,
            timeframe=timeframe,
            proposed_at=proposed_at,
            stop_loss_price=stop_loss_price,
            target_price=target_price,
            due_minutes=self._policy_due_minutes(
                proposed_at=proposed_at,
                future_bars=future_bars,
                requested_due_minutes=holding_window_minutes or max_hold_window_minutes,
                exit_policy=exit_policy,
            ),
        )

    def _policy_due_minutes(
        self,
        *,
        proposed_at: datetime,
        future_bars: list[dict[str, Any]],
        requested_due_minutes: int,
        exit_policy: dict[str, Any],
    ) -> int:
        requested = max(1, int(requested_due_minutes or 0))
        if not bool(exit_policy.get("equity_no_overnight_carry_enabled")):
            return requested
        session_close = self._same_day_session_close(
            proposed_at=proposed_at,
            future_bars=future_bars,
        )
        if session_close is None:
            return requested
        flatten_minutes = max(0, int(exit_policy.get("equity_flatten_minutes_before_close", 0) or 0))
        flatten_at = session_close - timedelta(minutes=flatten_minutes)
        requested_due_at = proposed_at + timedelta(minutes=requested)
        if requested_due_at <= flatten_at:
            return requested
        if flatten_at <= proposed_at:
            return requested
        return max(1, int((flatten_at - proposed_at).total_seconds() // 60))

    def _policy_entry_cutoff_active(
        self,
        *,
        proposed_at: datetime,
        future_bars: list[dict[str, Any]],
        exit_policy: dict[str, Any],
    ) -> bool:
        if not bool(exit_policy.get("equity_no_overnight_carry_enabled")):
            return False
        cutoff_minutes = max(
            0,
            int(exit_policy.get("equity_entry_cutoff_minutes_before_close", 0) or 0),
        )
        if cutoff_minutes <= 0:
            return False
        session_close = self._same_day_session_close(
            proposed_at=proposed_at,
            future_bars=future_bars,
        )
        if session_close is None:
            return False
        cutoff_at = session_close - timedelta(minutes=cutoff_minutes)
        return cutoff_at <= proposed_at < session_close

    def _same_day_session_close(
        self,
        *,
        proposed_at: datetime,
        future_bars: list[dict[str, Any]],
    ) -> datetime | None:
        same_day = [
            captured_at
            for captured_at in (self._to_datetime(item.get("captured_at")) for item in future_bars)
            if captured_at is not None
            and captured_at.date() == proposed_at.date()
            and captured_at >= proposed_at
        ]
        return max(same_day) if same_day else None

    def _evaluate_policy_checkpoint(
        self,
        *,
        proposal: dict[str, Any],
        future_bars: list[dict[str, Any]],
        timeframe: str,
        proposed_at: datetime,
        stop_loss_price: float | None,
        target_price: float | None,
        due_minutes: int,
    ) -> dict[str, Any] | None:
        if due_minutes <= 0:
            return None
        due_at = proposed_at + timedelta(minutes=due_minutes)
        return evaluate_shadow_checkpoint(
            checkpoint={
                "proposal_id": proposal["proposal_id"],
                "checkpoint_code": self._holding_window_code(due_minutes),
                "checkpoint_minutes": due_minutes,
                "due_at": due_at.isoformat(),
                "proposed_at": proposal["proposed_at"],
                "source": proposal["source"],
                "symbol": proposal["symbol"],
                "asset_class": proposal["asset_class"],
                "entry_price": proposal["entry_price"],
                "entry_price_gbp": proposal.get("entry_price_gbp"),
                "stop_loss_price": stop_loss_price,
                "target_price": target_price,
                "environment": "paper",
                "mode": "shadow",
                "source_environment": "backtest",
                "data_provider": "historical_store",
                "execution_provider": "simulator",
                "risk_pct": proposal.get("risk_pct", 0),
                "holding_window_code": self._holding_window_code(due_minutes),
                "holding_window_minutes": due_minutes,
                "break_even_trigger_price": proposal.get("break_even_trigger_price"),
                "trailing_stop_mode": proposal.get("trailing_stop_mode"),
                "raw_json": proposal,
            },
            bars=future_bars,
            as_of=due_at + timedelta(minutes=_timeframe_to_minutes(timeframe)),
            execution_spread_bps=self.config.shadow_execution_spread_bps,
            entry_slippage_bps=self.config.shadow_entry_slippage_bps,
            exit_slippage_bps=self.config.shadow_exit_slippage_bps,
            fixed_round_trip_cost_usd=self.config.shadow_fixed_round_trip_cost_usd,
            reference_notional_usd=self.config.paper_execution_default_notional_usd,
            profit_target_ladder_pct=self.config.shadow_profit_target_ladder_pct,
        )

    def _finalize_evaluation(
        self,
        *,
        evaluation: dict[str, Any],
        variant: dict[str, Any],
        baseline: dict[str, Any],
    ) -> dict[str, Any]:
        beats_baseline = (
            float(evaluation.get("net_return_after_costs", 0.0) or 0.0)
            > float(baseline.get("net_return_after_costs", 0.0) or 0.0)
            and float(evaluation.get("win_rate", 0.0) or 0.0)
            >= float(baseline.get("win_rate", 0.0) or 0.0)
        )
        beats_thresholds = (
            int(evaluation.get("sample_size", 0) or 0) >= int(self.config.research_min_proposals)
            and float(evaluation.get("net_return_after_costs", 0.0) or 0.0)
            >= float(self.config.research_min_net_return_pct)
            and float(evaluation.get("win_rate", 0.0) or 0.0)
            >= float(self.config.research_min_net_win_rate)
        )
        recommended_status = "rejected"
        diagnostics = dict((dict(evaluation.get("raw", {}) or {}).get("diagnostics", {}) or {}))
        data_adequacy = dict(diagnostics.get("data_adequacy", {}) or {})
        runtime_blocker = str(data_adequacy.get("zero_decision_reason", "") or diagnostics.get("runtime_blocker", "") or "")
        if runtime_blocker == "historical_bar_read_timeout" or bool(diagnostics.get("runtime_blocked")):
            recommended_status = "runtime_blocked"
            evaluation.setdefault("raw", {}).setdefault("diagnostics", diagnostics)
            diagnostics["coverage_status"] = "coverage_unproven"
            diagnostics["needs_replay_after_dataset_precompute"] = "yes"
            replay_coverage = dict(diagnostics.get("replay_coverage", {}) or {})
            replay_coverage.setdefault("coverage_status", "coverage_unproven")
            replay_coverage.setdefault("needs_full_history_replay", "yes")
            replay_coverage.setdefault("zero_outcome_reason", "runtime_blocked:historical_bar_read_timeout")
            diagnostics["replay_coverage"] = replay_coverage
            evaluation["raw"]["diagnostics"] = diagnostics
            return {
                **evaluation,
                "evaluation_id": self._evaluation_id(
                    variant_id=variant["variant_id"],
                    replay_id=str(evaluation.get("replay_id", "") or ""),
                    evaluated_at=evaluation["evaluated_at"],
                ),
                "baseline_variant_id": baseline["variant_id"],
                "baseline_strategy_key": f"{variant['base_strategy_id']}/{variant['profile_id']}/{variant['timeframe']}",
                "baseline_net_return_after_costs": float(
                    baseline.get("net_return_after_costs", 0.0) or 0.0
                ),
                "baseline_win_rate": float(baseline.get("win_rate", 0.0) or 0.0),
                "beats_baseline": False,
                "beats_thresholds": False,
                "recommended_status": recommended_status,
                "notes": (
                    "Research-only runtime_blocked: historical bar read timed out; "
                    "coverage_unproven; needs_replay_after_dataset_precompute."
                ),
            }
        if (
            variant["generation_reason"] != "baseline_profile"
            and beats_baseline
            and beats_thresholds
            and int(evaluation.get("sample_size", 0) or 0) > 0
        ):
            recommended_status = "paper_candidate_requires_manual_approval"
        elif int(evaluation.get("sample_size", 0) or 0) > 0:
            recommended_status = "evaluated"
        coverage = dict(diagnostics.get("replay_coverage", {}) or {})
        if str(coverage.get("full_available_history_used", "") or "") == "no":
            recommended_status = "needs_full_history_replay"
        return {
            **evaluation,
            "evaluation_id": self._evaluation_id(
                variant_id=variant["variant_id"],
                replay_id=str(evaluation.get("replay_id", "") or ""),
                evaluated_at=evaluation["evaluated_at"],
            ),
            "baseline_variant_id": baseline["variant_id"],
            "baseline_strategy_key": f"{variant['base_strategy_id']}/{variant['profile_id']}/{variant['timeframe']}",
            "baseline_net_return_after_costs": float(
                baseline.get("net_return_after_costs", 0.0) or 0.0
            ),
            "baseline_win_rate": float(baseline.get("win_rate", 0.0) or 0.0),
            "beats_baseline": beats_baseline,
            "beats_thresholds": beats_thresholds,
            "recommended_status": recommended_status,
            "notes": "Research-only. No paper or live approval has been changed.",
        }

    def _persist_evaluation(self, *, evaluation: dict[str, Any]) -> dict[str, Any]:
        return self.usage_ledger.record_strategy_variant_evaluation(**evaluation)

    def _generated_candidate_snapshot(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> dict[str, Any]:
        candidate_id = self._generated_candidate_id(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        if not candidate_id or not hasattr(self.usage_ledger, "list_strategy_variant_definitions"):
            return {
                "candidate_id": candidate_id,
                "lifecycle_status": "",
                "evaluation_status": "",
            }
        for row in reversed(
            list(
                self.usage_ledger.list_strategy_variant_definitions(
                    base_strategy_id=base_strategy_id,
                    profile_id=profile_id,
                    timeframe=timeframe,
                )
            )
        ):
            if str(row.get("variant_id", "") or "") != candidate_id:
                continue
            notes_payload = self._variant_definition_notes_payload(row.get("notes"))
            return {
                "candidate_id": candidate_id,
                "lifecycle_status": str(notes_payload.get("lifecycle_status", "") or ""),
                "evaluation_status": str(
                    row.get("evaluation_status", "")
                    or notes_payload.get("evaluation_status", "")
                    or ""
                ),
            }
        return {
            "candidate_id": candidate_id,
            "lifecycle_status": "",
            "evaluation_status": "",
        }

    def _persist_generated_candidate_execution_result(
        self,
        *,
        candidate_id: str,
        runtime_summary: dict[str, Any],
        variants_generated: int,
        evaluated_rows: list[dict[str, Any]],
        snapshot_before: dict[str, Any],
    ) -> dict[str, Any]:
        if not candidate_id:
            return {
                "lifecycle_status_before": str(snapshot_before.get("lifecycle_status", "") or ""),
                "lifecycle_status_after": "",
                "evaluation_status_before": str(snapshot_before.get("evaluation_status", "") or ""),
                "evaluation_status_after": "",
                "generated_candidate_evidence_at": "",
            }
        latest_evaluated_at = self._latest_evaluated_at(evaluated_rows)
        lifecycle_status, evaluation_status, research_status = self._generated_candidate_status_from_runtime(
            runtime_summary=runtime_summary,
        )
        notes = {
            "lifecycle_status": lifecycle_status,
            "evaluation_status": evaluation_status,
            "research_status": research_status,
            "variants_generated": int(variants_generated or 0),
            "variants_evaluated": int(runtime_summary.get("variants_evaluated", 0) or 0),
            "baseline_sample_size": int(runtime_summary.get("baseline_sample_size", 0) or 0),
            "best_variant_sample_size": int(runtime_summary.get("best_variant_sample_size", 0) or 0),
            "runtime_status": str(runtime_summary.get("runtime_status", "") or ""),
            "runtime_blocker": str(runtime_summary.get("runtime_blocker", "") or ""),
            "replay_coverage": dict(runtime_summary.get("replay_coverage", {}) or {}),
            "coverage_status": str(runtime_summary.get("coverage_status", "") or ""),
            "coverage_unproven_reason": str(runtime_summary.get("coverage_unproven_reason", "") or ""),
            "needs_full_history_replay": str(runtime_summary.get("needs_full_history_replay", "") or ""),
            "full_available_history_used": str(runtime_summary.get("full_available_history_used", "") or ""),
            "zero_outcome_reason": str(runtime_summary.get("zero_outcome_reason", "") or ""),
            "filter_stage_follow_on_research": dict(
                runtime_summary.get("filter_stage_follow_on_research", {}) or {}
            ),
            "generated_candidate_evidence_at": latest_evaluated_at.isoformat() if latest_evaluated_at else "",
            "updated_at": datetime.now().astimezone().isoformat(),
        }
        self.usage_ledger.update_strategy_variant_definition_status(
            variant_id=candidate_id,
            evaluation_status=evaluation_status,
            latest_evaluation_at=latest_evaluated_at,
            notes=json.dumps(notes, sort_keys=True),
        )
        return {
            "lifecycle_status_before": str(snapshot_before.get("lifecycle_status", "") or ""),
            "lifecycle_status_after": lifecycle_status,
            "evaluation_status_before": str(snapshot_before.get("evaluation_status", "") or ""),
            "evaluation_status_after": evaluation_status,
            "research_status_after": research_status,
            "generated_candidate_evidence_at": notes["generated_candidate_evidence_at"],
        }

    def _generated_candidate_status_from_runtime(
        self,
        *,
        runtime_summary: dict[str, Any],
    ) -> tuple[str, str, str]:
        runtime_status = str(runtime_summary.get("runtime_status", "") or "")
        if runtime_status == "runtime_blocked":
            return ("runtime_blocked", "runtime_blocked", "runtime_blocked")
        full_available_history_used = str(runtime_summary.get("full_available_history_used", "") or "")
        if full_available_history_used and full_available_history_used != "yes":
            return ("needs_full_history_replay", "needs_full_history_replay", "coverage_unproven")
        baseline_sample_size = int(runtime_summary.get("baseline_sample_size", 0) or 0)
        best_variant_sample_size = int(runtime_summary.get("best_variant_sample_size", 0) or 0)
        if baseline_sample_size > 0 or best_variant_sample_size > 0:
            return ("variant_research_completed", "evaluated", "variant_research_completed")
        zero_sample_reason = str(runtime_summary.get("zero_sample_reason", "") or "")
        runtime_blocker = str(runtime_summary.get("runtime_blocker", "") or "")
        follow_on = dict(runtime_summary.get("filter_stage_follow_on_research", {}) or {})
        template_health = str(follow_on.get("template_health_result", "") or "")
        if template_health == "template_too_sparse_or_reclaim_definition_invalid":
            return ("variant_research_completed", "evaluated_no_samples", template_health)
        if template_health == "reclaim_relaxation_grid_required_before_family_rejection":
            return (
                "variant_research_completed",
                "evaluated_no_samples",
                "needs_reclaim_relaxation_follow_on_research",
            )
        research_status = (
            "insufficient_history_after_variant_research"
            if runtime_blocker == "insufficient_crypto_history"
            or zero_sample_reason == "coverage_scan_found_bars_but_history_window_was_too_thin_for_range_breakout_replay"
            else "no_viable_signal_after_variant_research"
        )
        return ("variant_research_completed", "evaluated_no_samples", research_status)

    def _latest_evaluated_at(self, rows: list[dict[str, Any]]) -> datetime | None:
        latest: datetime | None = None
        for row in rows:
            evaluated_at = row.get("evaluated_at")
            if not isinstance(evaluated_at, datetime):
                continue
            if latest is None or evaluated_at > latest:
                latest = evaluated_at
        return latest

    def _variant_definition_notes_payload(self, raw_notes: Any) -> dict[str, Any]:
        text = str(raw_notes or "").strip()
        if not text:
            return {}
        try:
            payload = json.loads(text)
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _profile_from_variant(
        self,
        *,
        profile: StrategyProfile,
        variant: dict[str, Any],
    ) -> StrategyProfile:
        params = dict(variant["params_json"])
        holding_window_minutes = int(params.get("holding_window_minutes", profile.holding_window_minutes) or profile.holding_window_minutes)
        parameter_overrides = {
            key: value
            for key, value in params.items()
            if key not in {"holding_window_minutes", "stop_loss_pct", "target_multiple"}
        }
        return replace(
            profile,
            holding_window_code=self._holding_window_code(holding_window_minutes),
            holding_window_minutes=holding_window_minutes,
            stop_loss_pct=float(params.get("stop_loss_pct", profile.stop_loss_pct)),
            target_multiple=float(params.get("target_multiple", profile.target_multiple)),
            parameters={**profile.parameters, **parameter_overrides},
        )

    def _variant_reference(
        self,
        *,
        row: dict[str, Any],
        created: bool,
        selection_reason: str,
    ) -> dict[str, Any]:
        return {
            "variant_id": str(row.get("variant_id", "") or ""),
            "generation_reason": str(row.get("generation_reason", "") or ""),
            "enabled": bool(row.get("enabled")),
            "params_json": dict(row.get("params_json", {}) or {}),
            "created": created,
            "selection_reason": selection_reason,
        }

    def _create_follow_on_variants(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
        parent_definition: dict[str, Any],
        failure_reasons: list[str],
        max_new_variants: int,
    ) -> list[dict[str, Any]]:
        if max_new_variants <= 0:
            return []
        profile = self._resolve_profile(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        parent_params = {
            key: value
            for key, value in dict(parent_definition.get("params_json", {}) or {}).items()
            if key != _GENERATED_CANDIDATE_METADATA_KEY
        }
        now = datetime.now().astimezone()
        specs = self._follow_on_variant_specs(
            profile=profile,
            parent_params=parent_params,
            failure_reasons=failure_reasons,
        )
        created_rows: list[dict[str, Any]] = []
        seen_hashes = {
            self._params_hash(dict(row.get("params_json", {}) or {}))
            for row in self.usage_ledger.list_strategy_variant_definitions(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
        }
        for reason, overrides in specs:
            if len(created_rows) >= max_new_variants:
                break
            params = {**parent_params, **overrides}
            params_hash = self._params_hash(params)
            if params_hash in seen_hashes:
                continue
            seen_hashes.add(params_hash)
            row = self.usage_ledger.ensure_strategy_variant_definition(
                variant_id=self._build_variant_id(
                    base_strategy_id=base_strategy_id,
                    profile_id=profile_id,
                    timeframe=timeframe,
                    params=params,
                ),
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
                params=params,
                created_at=now,
                created_by="variant_failure_follow_on",
                generation_reason=reason,
                parent_variant_id=str(parent_definition.get("variant_id", "") or ""),
                evaluation_status="pending",
            )
            created_rows.append(
                self._variant_reference(
                    row=row,
                    created=True,
                    selection_reason="diagnosis_driven_follow_on_variant",
                )
            )
        return created_rows

    def _follow_on_variant_specs(
        self,
        *,
        profile: StrategyProfile,
        parent_params: dict[str, Any],
        failure_reasons: list[str],
    ) -> list[tuple[str, dict[str, Any]]]:
        stop_loss_pct = float(parent_params.get("stop_loss_pct", profile.stop_loss_pct) or profile.stop_loss_pct)
        target_multiple = float(parent_params.get("target_multiple", profile.target_multiple) or profile.target_multiple)
        holding_window_minutes = int(
            parent_params.get("holding_window_minutes", profile.holding_window_minutes)
            or profile.holding_window_minutes
        )
        specs: list[tuple[str, dict[str, Any]]] = []
        is_dip_rebound = (
            str(profile.strategy_id or "") == "crypto_research.dip_rebound"
            or (str(profile.family or "") == "crypto_research" and profile.profile_id == "dip_rebound")
        )
        dip_min_pullback_pct = float(
            parent_params.get("min_pullback_pct", profile.parameters.get("min_pullback_pct", 0.25))
            or profile.parameters.get("min_pullback_pct", 0.25)
            or 0.25
        )
        dip_max_pullback_pct = float(
            parent_params.get("max_pullback_pct", profile.parameters.get("max_pullback_pct", 2.5))
            or profile.parameters.get("max_pullback_pct", 2.5)
            or 2.5
        )
        dip_min_volume_gbp = float(
            parent_params.get("min_volume_gbp", profile.parameters.get("min_volume_gbp", 50_000.0))
            or profile.parameters.get("min_volume_gbp", 50_000.0)
            or 50_000.0
        )
        dip_max_spread_pct = float(
            parent_params.get("max_spread_pct", profile.parameters.get("max_spread_pct", 0.25))
            or profile.parameters.get("max_spread_pct", 0.25)
            or 0.25
        )
        if (
            (
                profile.profile_id == "liquidation_wick_reclaim"
                or profile.profile_id.startswith("liquidation_wick_reclaim_")
            )
            and (
                "reclaim_condition_zero_stage" in failure_reasons
                or "no_trades_generated" in failure_reasons
                or "no_usable_replay_decisions" in failure_reasons
            )
        ):
            specs.extend(self._liquidation_wick_reclaim_follow_on_specs(parent_params=parent_params))
        if "sample_size_too_small" in failure_reasons:
            if "min_discovery_score" in parent_params:
                specs.append(("sample_size_loosen_discovery", {"min_discovery_score": round(max(0.1, float(parent_params.get("min_discovery_score", 0.0) or 0.0) - 0.5), 6)}))
            if "min_trade_count" in parent_params:
                specs.append(("sample_size_loosen_trade_count", {"min_trade_count": max(1, int(parent_params.get("min_trade_count", 1) or 1) - 1)}))
            if "preferred_min_trade_count" in parent_params:
                specs.append(("sample_size_loosen_preferred_trade_count", {"preferred_min_trade_count": max(1, int(parent_params.get("preferred_min_trade_count", 1) or 1) - 1)}))
            if is_dip_rebound:
                specs.append(("sample_size_shallower_dip_entry", {"min_pullback_pct": round(max(0.01, dip_min_pullback_pct - 0.05), 6)}))
                specs.append(("sample_size_wider_dip_pullback_ceiling", {"max_pullback_pct": round(min(10.0, dip_max_pullback_pct + 0.25), 6)}))
                specs.append(("sample_size_lower_dip_volume_floor", {"min_volume_gbp": round(max(0.0, dip_min_volume_gbp * 0.75), 6)}))
                specs.append(("sample_size_wider_dip_spread_ceiling", {"max_spread_pct": round(min(5.0, dip_max_spread_pct + 0.05), 6)}))
        if "net_return_below_threshold" in failure_reasons:
            specs.append(("return_adjust_holding_window", {"holding_window_minutes": min(holding_window_minutes * 2, 10080)}))
            specs.append(("return_adjust_target_multiple", {"target_multiple": round(max(1.1, target_multiple - 0.2), 6)}))
            if "min_expected_net_move_pct" in parent_params:
                specs.append(("return_adjust_expected_move", {"min_expected_net_move_pct": round(max(0.0, float(parent_params.get("min_expected_net_move_pct", 0.0) or 0.0) - 0.1), 6)}))
        if "too_many_stop_hits" in failure_reasons:
            specs.append(("stop_hits_wider_stop", {"stop_loss_pct": round(stop_loss_pct * 1.1, 6)}))
            if "min_discovery_score" in parent_params:
                specs.append(("stop_hits_stricter_entry", {"min_discovery_score": round(float(parent_params.get("min_discovery_score", 0.0) or 0.0) + 0.5, 6)}))
        if "too_many_time_exits" in failure_reasons:
            specs.append(("time_exits_longer_hold", {"holding_window_minutes": min(holding_window_minutes * 2, 10080)}))
            specs.append(("time_exits_lower_target", {"target_multiple": round(max(1.1, target_multiple - 0.15), 6)}))
        if "concentration_fragility" in failure_reasons:
            if "min_trade_count" in parent_params:
                specs.append(("fragility_lower_trade_floor", {"min_trade_count": max(1, int(parent_params.get("min_trade_count", 1) or 1) - 1)}))
            if "preferred_min_trade_count" in parent_params:
                specs.append(("fragility_lower_preferred_trade_floor", {"preferred_min_trade_count": max(1, int(parent_params.get("preferred_min_trade_count", 1) or 1) - 1)}))
            if is_dip_rebound:
                specs.append(("fragility_lower_dip_volume_floor", {"min_volume_gbp": round(max(0.0, dip_min_volume_gbp * 0.80), 6)}))
                specs.append(("fragility_wider_dip_spread_ceiling", {"max_spread_pct": round(min(5.0, dip_max_spread_pct + 0.05), 6)}))
        if "win_rate_below_threshold" in failure_reasons:
            if "min_discovery_score" in parent_params:
                specs.append(("win_rate_stricter_entry", {"min_discovery_score": round(float(parent_params.get("min_discovery_score", 0.0) or 0.0) + 0.5, 6)}))
                specs.append(("win_rate_much_stricter_entry", {"min_discovery_score": round(float(parent_params.get("min_discovery_score", 0.0) or 0.0) + 1.0, 6)}))
            if "min_volume_ratio" in parent_params:
                specs.append(("win_rate_higher_volume_confirmation", {"min_volume_ratio": round(float(parent_params.get("min_volume_ratio", 0.0) or 0.0) + 0.10, 6)}))
            if "min_trade_count" in parent_params:
                specs.append(("win_rate_higher_trade_count", {"min_trade_count": max(1, int(parent_params.get("min_trade_count", 1) or 1) + 1)}))
                specs.append(("win_rate_much_higher_trade_count", {"min_trade_count": max(1, int(parent_params.get("min_trade_count", 1) or 1) + 10)}))
            if "preferred_min_trade_count" in parent_params:
                specs.append(("win_rate_higher_preferred_trade_count", {"preferred_min_trade_count": max(1, int(parent_params.get("preferred_min_trade_count", 1) or 1) + 1)}))
            if "min_movement_pct" in parent_params:
                specs.append(("win_rate_stronger_movement_confirmation", {"min_movement_pct": round(float(parent_params.get("min_movement_pct", 0.0) or 0.0) + 0.05, 6)}))
            if "max_movement_pct" in parent_params:
                current_max_movement = float(parent_params.get("max_movement_pct", 0.0) or 0.0)
                specs.append(("win_rate_deeper_snapback_pullback", {"max_movement_pct": round(current_max_movement - 0.03, 6)}))
                specs.append(("win_rate_much_deeper_snapback_pullback", {"max_movement_pct": round(current_max_movement - 0.07, 6)}))
            if "min_body_reclaim_ratio" in parent_params:
                specs.append(("win_rate_stricter_body_reclaim", {"min_body_reclaim_ratio": round(min(0.95, float(parent_params.get("min_body_reclaim_ratio", 0.0) or 0.0) + 0.05), 6)}))
            if "min_close_to_high_ratio" in parent_params:
                specs.append(("win_rate_stricter_close_to_high", {"min_close_to_high_ratio": round(min(0.98, float(parent_params.get("min_close_to_high_ratio", 0.0) or 0.0) + 0.03), 6)}))
            if "max_close_below_vwap_pct" in parent_params:
                specs.append(("win_rate_tighter_vwap_reclaim", {"max_close_below_vwap_pct": round(max(0.0, float(parent_params.get("max_close_below_vwap_pct", 0.0) or 0.0) - 0.05), 6)}))
            if "max_pullback_pct" in parent_params:
                specs.append(("win_rate_narrower_pullback_ceiling", {"max_pullback_pct": round(max(0.05, float(parent_params.get("max_pullback_pct", 0.0) or 0.0) - 0.20), 6)}))
            if is_dip_rebound:
                specs.append(("win_rate_deeper_dip_entry", {"min_pullback_pct": round(min(5.0, dip_min_pullback_pct + 0.05), 6)}))
                specs.append(("win_rate_tighter_dip_spread", {"max_spread_pct": round(max(0.01, dip_max_spread_pct * 0.85), 6)}))
                specs.append(("win_rate_higher_dip_volume_floor", {"min_volume_gbp": round(min(10_000_000.0, dip_min_volume_gbp * 1.25), 6)}))
        if "max_drawdown_too_high" in failure_reasons:
            specs.append(("drawdown_tighter_stop", {"stop_loss_pct": round(max(0.005, stop_loss_pct * 0.85), 6)}))
            specs.append(("drawdown_lower_target", {"target_multiple": round(max(1.1, target_multiple - 0.20), 6)}))
            if "max_movement_pct" in parent_params:
                current_max_movement = float(parent_params.get("max_movement_pct", 0.0) or 0.0)
                specs.append(("drawdown_deeper_snapback_pullback", {"max_movement_pct": round(current_max_movement - 0.05, 6)}))
            if "min_discovery_score" in parent_params:
                specs.append(("drawdown_stricter_discovery", {"min_discovery_score": round(float(parent_params.get("min_discovery_score", 0.0) or 0.0) + 0.75, 6)}))
            if "min_trade_count" in parent_params:
                specs.append(("drawdown_higher_trade_count", {"min_trade_count": max(1, int(parent_params.get("min_trade_count", 1) or 1) + 10)}))
            if is_dip_rebound:
                specs.append(("drawdown_deeper_dip_entry", {"min_pullback_pct": round(min(5.0, dip_min_pullback_pct + 0.10), 6)}))
                specs.append(
                    (
                        "drawdown_narrower_dip_pullback_ceiling",
                        {"max_pullback_pct": round(max(0.05, dip_min_pullback_pct + 0.05, dip_max_pullback_pct - 0.25), 6)},
                    )
                )
                specs.append(("drawdown_tighter_dip_spread", {"max_spread_pct": round(max(0.01, dip_max_spread_pct * 0.80), 6)}))
        if "score_below_threshold" in failure_reasons:
            specs.append(("score_higher_target_multiple", {"target_multiple": round(target_multiple + 0.20, 6)}))
            specs.append(("score_shorter_holding_window", {"holding_window_minutes": max(15, holding_window_minutes // 2)}))
            if "min_expected_net_move_pct" in parent_params:
                specs.append(("score_cost_aware_expected_move", {"min_expected_net_move_pct": round(float(parent_params.get("min_expected_net_move_pct", 0.0) or 0.0) + 0.25, 6)}))
            if "max_movement_pct" in parent_params:
                current_max_movement = float(parent_params.get("max_movement_pct", 0.0) or 0.0)
                specs.append(("score_deeper_snapback_pullback", {"max_movement_pct": round(current_max_movement - 0.10, 6)}))
            if is_dip_rebound:
                specs.append(("score_deeper_dip_entry", {"min_pullback_pct": round(min(5.0, dip_min_pullback_pct + 0.10), 6)}))
                specs.append(("score_higher_dip_volume_floor", {"min_volume_gbp": round(min(10_000_000.0, dip_min_volume_gbp * 1.15), 6)}))
        return specs

    def _liquidation_wick_reclaim_follow_on_specs(
        self,
        *,
        parent_params: dict[str, Any],
    ) -> list[tuple[str, dict[str, Any]]]:
        baseline_body = float(parent_params.get("min_body_reclaim_ratio", 0.55) or 0.55)
        return [
            ("reclaim_body_relaxed_050", {"min_body_reclaim_ratio": min(0.50, baseline_body)}),
            ("reclaim_body_relaxed_045", {"min_body_reclaim_ratio": min(0.45, baseline_body)}),
            ("reclaim_body_relaxed_040", {"min_body_reclaim_ratio": min(0.40, baseline_body)}),
            ("reclaim_body_relaxed_035", {"min_body_reclaim_ratio": min(0.35, baseline_body)}),
            (
                "reclaim_close_price_075",
                {"reclaim_mode": "close_price_reclaim", "min_close_reclaim_ratio": 0.75},
            ),
            (
                "reclaim_close_price_050",
                {"reclaim_mode": "close_price_reclaim", "min_close_reclaim_ratio": 0.50},
            ),
            (
                "reclaim_partial_035",
                {"reclaim_mode": "partial_reclaim", "min_partial_reclaim_ratio": 0.35},
            ),
            (
                "reclaim_partial_030",
                {"reclaim_mode": "partial_reclaim", "min_partial_reclaim_ratio": 0.30},
            ),
            ("reclaim_wick_midpoint", {"reclaim_mode": "wick_midpoint_reclaim"}),
            (
                "reclaim_next_bar_045",
                {"reclaim_mode": "next_bar_reclaim", "min_next_bar_reclaim_ratio": 0.45},
            ),
            (
                "reclaim_next_bar_035",
                {"reclaim_mode": "next_bar_reclaim", "min_next_bar_reclaim_ratio": 0.35},
            ),
        ]

    def _next_action_for_failure_reasons(
        self,
        *,
        failure_reasons: list[str],
        created_count: int,
    ) -> str:
        if created_count > 0:
            return "evaluate_new_failure_diagnosis_variants"
        if "sample_size_too_small" in failure_reasons:
            return "move_to_another_strategy_profile_timeframe_or_expand_existing_data_window"
        if "insufficient_data_coverage" in failure_reasons:
            return "move_to_another_strategy_profile_timeframe"
        return "move_to_another_strategy_profile_timeframe"

    def _variant_params_from_profile(self, profile: StrategyProfile) -> dict[str, Any]:
        params = {
            "stop_loss_pct": float(profile.stop_loss_pct),
            "target_multiple": float(profile.target_multiple),
        }
        for key, value in profile.parameters.items():
            if key == "estimated_round_trip_cost_pct":
                continue
            if isinstance(value, bool):
                params[key] = value
            elif isinstance(value, int):
                params[key] = int(value)
            elif isinstance(value, float):
                if value == 0.0:
                    continue
                params[key] = float(value)
        return params

    def _holding_window_code(self, minutes: int) -> str:
        minute_value = max(1, int(minutes or 0))
        if minute_value % (60 * 24 * 7) == 0:
            return f"{minute_value // (60 * 24 * 7)}w"
        if minute_value % (60 * 24) == 0:
            return f"{minute_value // (60 * 24)}d"
        if minute_value % 60 == 0:
            return f"{minute_value // 60}h"
        return f"{minute_value}m"

    def _load_variant_history(
        self,
        *,
        profile: StrategyProfile,
        timeframe: str,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        symbols: list[str] | None = None,
        runtime_deadline: float | None = None,
        bounded_diagnosis: bool = False,
        history_cache: dict[tuple[Any, ...], dict[str, Any]] | None = None,
        max_symbols: int | None = None,
        skip_coverage_scan: bool = False,
        force_full_history_replay: bool = False,
        max_replay_timestamps: int | None = None,
    ) -> dict[str, Any]:
        resolved_end_at = end_at or datetime.now().astimezone()
        replay_days = max(
            1,
            int(
                getattr(
                    self.config,
                    "diagnosis_replay_default_days" if bounded_diagnosis else "historical_replay_default_days",
                    getattr(self.config, "historical_replay_default_days", 30),
                ) or getattr(self.config, "historical_replay_default_days", 30)
            ),
        )
        resolved_start_at = start_at or (resolved_end_at - timedelta(days=replay_days))
        supported_windows = _supported_checkpoint_windows(
            timeframe=timeframe,
            checkpoint_windows=self.config.shadow_checkpoint_windows,
        )
        lookahead_minutes = _max_checkpoint_window_minutes(supported_windows)
        asset_classes = set(profile.asset_classes)
        asset_class = "crypto" if "crypto" in asset_classes and "equity" not in asset_classes else "equity"
        if "crypto" in asset_classes and "equity" not in asset_classes:
            sources = ["alpaca_crypto_data"]
            default_symbols = list(self.config.discovery_crypto_symbols)
        else:
            sources = ["alpaca_market_data"]
            default_symbols = list(self.config.discovery_equity_symbols)
        resolved_symbols = self._filter_symbols_for_asset_class(
            symbols=list(symbols or default_symbols),
            asset_class=asset_class,
            default_symbols=default_symbols,
        )
        if symbols is None:
            try:
                resolved_symbols = self._bounded_target_symbols(
                    asset_class=asset_class,
                    timeframe=timeframe,
                    start_at=resolved_start_at,
                    end_at=resolved_end_at,
                    default_symbols=resolved_symbols,
                    bounded_diagnosis=bounded_diagnosis,
                    max_symbols=max_symbols,
                    skip_coverage_scan=skip_coverage_scan or force_full_history_replay,
                )
            except Exception as exc:
                if self._is_runtime_budget_blocker(exc):
                    return self._runtime_blocked_history(
                        profile=profile,
                        timeframe=timeframe,
                        requested_start_at=resolved_start_at,
                        requested_end_at=resolved_end_at,
                        requested_symbols=resolved_symbols,
                        runtime_blocker="historical_bar_read_timeout",
                )
                raise
        bounded_symbols = [str(symbol).upper() for symbol in resolved_symbols]
        available_coverage = self._available_historical_coverage(
            asset_class=asset_class,
            timeframe=timeframe,
            symbols=bounded_symbols,
        )
        cache_key = (
            profile.strategy_id,
            profile.profile_id,
            timeframe,
            resolved_start_at.isoformat(),
            resolved_end_at.isoformat(),
            tuple(bounded_symbols),
            bool(bounded_diagnosis),
            bool(force_full_history_replay),
            int(max_replay_timestamps if max_replay_timestamps is not None else -1),
        )
        if history_cache is not None and cache_key in history_cache:
            return history_cache[cache_key]
        if runtime_deadline is not None and monotonic() >= runtime_deadline:
            return self._runtime_blocked_history(
                profile=profile,
                timeframe=timeframe,
                requested_start_at=resolved_start_at,
                requested_end_at=resolved_end_at,
                requested_symbols=resolved_symbols,
                runtime_blocker="historical_bar_read_timeout",
            )
        try:
            effective_max_symbols = max(
                1,
                int(
                    (len(bounded_symbols) if force_full_history_replay else None)
                    or max_symbols
                    or getattr(
                        self.config,
                        "strategy_variant_research_symbol_limit",
                        len(bounded_symbols) or 1,
                    )
                    or len(bounded_symbols)
                    or 1
                ),
            )
            configured_max_bars_per_symbol = max(
                1,
                int(getattr(self.config, "strategy_variant_research_max_bars_per_symbol", 400) or 400),
            )
            required_bars_per_symbol = self._required_bars_per_symbol(
                timeframe=timeframe,
                start_at=resolved_start_at,
                end_at=resolved_end_at,
                lookahead_minutes=lookahead_minutes,
                lookback_periods=20,
            )
            max_bars_per_symbol = (
                0
                if force_full_history_replay
                else max(configured_max_bars_per_symbol, required_bars_per_symbol)
            )
            bounded_symbols = bounded_symbols[:effective_max_symbols]
            rows = self.usage_ledger.list_historical_bars(
                timeframe=timeframe,
                sources=sources,
                start_at=resolved_start_at,
                end_at=resolved_end_at + timedelta(minutes=lookahead_minutes),
                symbols=bounded_symbols,
                per_symbol_limit=max_bars_per_symbol if max_bars_per_symbol > 0 else None,
                limit=effective_max_symbols * max_bars_per_symbol if max_bars_per_symbol > 0 else None,
            )
        except Exception as exc:
            if self._is_runtime_budget_blocker(exc):
                return self._runtime_blocked_history(
                    profile=profile,
                    timeframe=timeframe,
                    requested_start_at=resolved_start_at,
                    requested_end_at=resolved_end_at,
                    requested_symbols=bounded_symbols,
                    runtime_blocker="historical_bar_read_timeout",
                )
            raise
        grouped_by_timestamp: dict[datetime, list[dict[str, Any]]] = defaultdict(list)
        bars_by_symbol: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        timestamps_by_symbol: dict[tuple[str, str], list[datetime]] = defaultdict(list)
        for row in rows:
            bar_timestamp = row.get("bar_timestamp")
            if not isinstance(bar_timestamp, datetime):
                continue
            normalized = dict(row)
            normalized["captured_at"] = bar_timestamp
            grouped_by_timestamp[bar_timestamp].append(normalized)
            key = (str(normalized.get("source", "")), str(normalized.get("symbol", "")))
            bars_by_symbol[key].append(normalized)
            timestamps_by_symbol[key].append(bar_timestamp)
        ordered_timestamps = sorted(grouped_by_timestamp.keys())
        replay_timestamps = [
            timestamp
            for timestamp in ordered_timestamps
            if resolved_start_at <= timestamp < resolved_end_at
        ]
        stored_symbols_seen = sorted(
            {
                str(row.get("symbol", "") or "").upper()
                for row in rows
                if str(row.get("symbol", "") or "").strip()
            }
        )
        history = {
            "grouped_by_timestamp": grouped_by_timestamp,
            "bars_by_symbol": bars_by_symbol,
            "timestamps_by_symbol": timestamps_by_symbol,
            "eligible_timestamps": _eligible_replay_timestamps(
                timestamps=ordered_timestamps,
                replay_timestamps=replay_timestamps,
                supported_windows=supported_windows,
                max_timestamps=(
                    int(max_replay_timestamps)
                    if max_replay_timestamps is not None
                    else int(self.config.historical_replay_max_timestamps)
                ),
            ),
            "supported_windows": supported_windows,
            "dataset_id": self._dataset_id(profile=profile, timeframe=timeframe),
            "requested_start_at": resolved_start_at,
            "requested_end_at": resolved_end_at,
            "effective_end_at": resolved_end_at + timedelta(minutes=lookahead_minutes),
            "earliest_bar_timestamp": ordered_timestamps[0] if ordered_timestamps else None,
            "latest_bar_timestamp": ordered_timestamps[-1] if ordered_timestamps else None,
            "total_bars": len(rows),
            "symbols_covered": stored_symbols_seen,
            "requested_symbols": bounded_symbols,
            "requested_symbol_mapping": [
                {
                    "requested_symbol": str(symbol),
                    "normalized_symbol": str(symbol).upper(),
                    "matched_stored_symbol": str(symbol).upper() in stored_symbols_seen,
                }
                for symbol in bounded_symbols
            ],
            "source_filters": list(sources),
            "asset_class_filter": asset_class,
            "timeframe_filter": timeframe,
            "lookahead_minutes": lookahead_minutes,
            "configured_max_bars_per_symbol": configured_max_bars_per_symbol,
            "required_bars_per_symbol": required_bars_per_symbol,
            "effective_max_bars_per_symbol": max_bars_per_symbol,
            "available_coverage": available_coverage,
            "full_history_replay_requested": bool(force_full_history_replay),
            "max_replay_timestamps_applied": (
                int(max_replay_timestamps)
                if max_replay_timestamps is not None
                else int(self.config.historical_replay_max_timestamps)
            ),
        }
        if history_cache is not None:
            history_cache[cache_key] = history
        return history

    def _generated_candidate_metadata_for_identity(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> dict[str, Any]:
        if not hasattr(self.usage_ledger, "list_strategy_variant_definitions"):
            return {}
        rows = list(
            self.usage_ledger.list_strategy_variant_definitions(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            )
        )
        for row in reversed(rows):
            params = dict(row.get("params_json", {}) or {})
            metadata = dict(params.get(_GENERATED_CANDIDATE_METADATA_KEY, {}) or {})
            if metadata:
                return metadata
            if str(row.get("generation_reason", "") or "") == "research_expansion_candidate":
                return self._variant_definition_notes_payload(row.get("notes"))
        return {}

    def _is_generated_replay_context(
        self,
        *,
        variant: dict[str, Any],
        generated_replay_context: dict[str, Any],
    ) -> bool:
        if generated_replay_context:
            return True
        params = dict(variant.get("params_json", {}) or {})
        return bool(dict(params.get(_GENERATED_CANDIDATE_METADATA_KEY, {}) or {}))

    def _generated_candidate_full_replay_scope(
        self,
        *,
        profile: StrategyProfile,
        timeframe: str,
    ) -> dict[str, Any]:
        asset_class = self._asset_class_for_profile(profile)
        configured_symbols = self._default_symbols_for_asset_class(asset_class=asset_class)
        coverage = self._available_historical_coverage(
            asset_class=asset_class,
            timeframe=timeframe,
            symbols=configured_symbols,
        )
        available_start = coverage.get("available_data_start")
        available_end = coverage.get("available_data_end")
        possible = (
            isinstance(available_start, datetime)
            and isinstance(available_end, datetime)
            and int(coverage.get("available_rows", 0) or 0) > 0
        )
        reason = "full_configured_universe_available" if possible else "no_available_data_for_configured_universe"
        return {
            "asset_class": asset_class,
            "timeframe": timeframe,
            "configured_universe_symbols": configured_symbols,
            "available_coverage": coverage,
            "start_at": available_start,
            "end_at": available_end,
            "full_replay_possible": possible,
            "reason": reason,
        }

    def _available_historical_coverage(
        self,
        *,
        asset_class: str,
        timeframe: str,
        symbols: list[str],
    ) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        try:
            rows = list(
                self.usage_ledger.summarize_historical_bar_coverage(
                    asset_class=asset_class or None,
                    symbols=[str(symbol).upper() for symbol in symbols if str(symbol or "").strip()],
                    timeframes=[timeframe] if timeframe else [],
                )
            )
        except Exception as exc:
            return {
                "available_data_start": None,
                "available_data_end": None,
                "available_symbols": [],
                "available_rows": 0,
                "coverage_error": f"{type(exc).__name__}: {exc}",
            }
        starts = [
            row.get("earliest_bar_timestamp")
            for row in rows
            if isinstance(row.get("earliest_bar_timestamp"), datetime)
        ]
        ends = [
            row.get("latest_bar_timestamp")
            for row in rows
            if isinstance(row.get("latest_bar_timestamp"), datetime)
        ]
        return {
            "available_data_start": min(starts) if starts else None,
            "available_data_end": max(ends) if ends else None,
            "available_symbols": sorted(
                {
                    str(row.get("symbol", "") or "").upper()
                    for row in rows
                    if int(row.get("row_count", 0) or 0) > 0 and str(row.get("symbol", "") or "").strip()
                }
            ),
            "available_rows": sum(int(row.get("row_count", 0) or 0) for row in rows),
            "coverage_error": "",
        }

    def _build_replay_coverage_diagnostics(
        self,
        *,
        variant: dict[str, Any],
        profile: StrategyProfile,
        timeframe: str,
        history: dict[str, Any],
        diagnostics: dict[str, Any],
        outcomes_recorded: int,
        generated_replay_context: dict[str, Any],
    ) -> dict[str, Any]:
        available = dict(history.get("available_coverage", {}) or {})
        if not available:
            available = self._available_historical_coverage(
                asset_class=self._asset_class_for_profile(profile),
                timeframe=timeframe,
                symbols=list(history.get("requested_symbols", []) or []),
            )
        metadata = dict(generated_replay_context.get("metadata", {}) or {})
        full_replay_scope = dict(generated_replay_context.get("full_replay_scope", {}) or {})
        if not metadata:
            params = dict(variant.get("params_json", {}) or {})
            metadata = dict(params.get(_GENERATED_CANDIDATE_METADATA_KEY, {}) or {})
        requested_symbols = self._symbol_list(history.get("requested_symbols", []))
        available_symbols = self._symbol_list(available.get("available_symbols", []))
        tested_symbols = self._symbol_list(history.get("symbols_covered", []))
        available_start = available.get("available_data_start")
        available_end = available.get("available_data_end")
        tested_start = history.get("requested_start_at")
        tested_end = history.get("requested_end_at")
        available_rows = int(available.get("available_rows", 0) or 0)
        replay_rows_used = int(history.get("total_bars", 0) or 0)
        reasons = self._full_history_replay_gap_reasons(
            generated_replay_context=generated_replay_context,
            history=history,
            available=available,
            available_symbols=available_symbols,
            tested_symbols=tested_symbols,
            available_start=available_start,
            available_end=available_end,
            tested_start=tested_start,
            tested_end=tested_end,
            available_rows=available_rows,
            replay_rows_used=replay_rows_used,
        )
        zero_outcome_reason = self._zero_outcome_reason(
            history=history,
            diagnostics=diagnostics,
            outcomes_recorded=outcomes_recorded,
        )
        full_used = "no" if reasons else "yes"
        return {
            "variant_id": str(variant.get("variant_id", "") or ""),
            "generated_candidate_id": str(generated_replay_context.get("candidate_id", "") or metadata.get("candidate_id", "") or ""),
            "template_id": str(metadata.get("template_id", "") or ""),
            "asset_class": self._asset_class_for_profile(profile),
            "timeframe": timeframe,
            "available_data_start": self._iso_or_none(available_start),
            "available_data_end": self._iso_or_none(available_end),
            "tested_replay_start": self._iso_or_none(tested_start),
            "tested_replay_end": self._iso_or_none(tested_end),
            "available_symbols": available_symbols,
            "configured_universe_symbols": self._symbol_list(
                full_replay_scope.get("configured_universe_symbols", requested_symbols)
            ),
            "tested_symbols": tested_symbols,
            "available_rows": available_rows,
            "replay_rows_used": replay_rows_used,
            "replay_windows_tested": int(len(list(history.get("eligible_timestamps", []) or []))),
            "outcomes_recorded": int(outcomes_recorded or 0),
            "full_available_history_used": full_used,
            "if_no_exact_reason": "; ".join(reasons) if reasons else "",
            "coverage_status": "fully_evaluated" if full_used == "yes" else "coverage_unproven",
            "needs_full_history_replay": "yes" if full_used != "yes" else "no",
            "zero_outcome_reason": zero_outcome_reason,
        }

    def _full_history_replay_gap_reasons(
        self,
        *,
        generated_replay_context: dict[str, Any],
        history: dict[str, Any],
        available: dict[str, Any],
        available_symbols: list[str],
        tested_symbols: list[str],
        available_start: Any,
        available_end: Any,
        tested_start: Any,
        tested_end: Any,
        available_rows: int,
        replay_rows_used: int,
    ) -> list[str]:
        reasons: list[str] = []
        if generated_replay_context and str(generated_replay_context.get("full_replay_requested", "") or "") != "yes":
            reasons.append("generated_full_history_replay_not_requested")
        if str(available.get("coverage_error", "") or ""):
            reasons.append(f"available_coverage_query_failed:{available.get('coverage_error')}")
        if available_rows <= 0:
            reasons.append("no_available_data_for_configured_universe")
        if not list(history.get("requested_symbols", []) or []):
            reasons.append("universe_empty")
        if isinstance(available_start, datetime) and isinstance(tested_start, datetime) and tested_start > available_start:
            reasons.append("tested_replay_start_after_available_data_start")
        if isinstance(available_end, datetime) and isinstance(tested_end, datetime) and tested_end < available_end:
            reasons.append("tested_replay_end_before_available_data_end")
        missing_symbols = sorted(set(available_symbols) - set(tested_symbols))
        if missing_symbols:
            reasons.append("available_symbols_not_loaded:" + ",".join(missing_symbols))
        if available_rows > 0 and replay_rows_used < available_rows:
            reasons.append(f"replay_rows_used_less_than_available_rows:{replay_rows_used}/{available_rows}")
        if int(history.get("max_replay_timestamps_applied", 0) or 0) > 0:
            reasons.append(f"replay_timestamps_capped:{int(history.get('max_replay_timestamps_applied', 0) or 0)}")
        if history.get("runtime_blocked"):
            reasons.append(f"runtime_blocked:{history.get('runtime_blocker', '') or 'unknown'}")
        return list(dict.fromkeys(reason for reason in reasons if reason))

    def _zero_outcome_reason(
        self,
        *,
        history: dict[str, Any],
        diagnostics: dict[str, Any],
        outcomes_recorded: int,
    ) -> str:
        if int(outcomes_recorded or 0) > 0:
            return ""
        if not list(history.get("requested_symbols", []) or []):
            return "universe_empty"
        if not list(history.get("supported_windows", []) or []):
            return "unsupported_timeframe"
        total_bars = int(history.get("total_bars", 0) or 0)
        eligible_windows = int(len(list(history.get("eligible_timestamps", []) or [])))
        if total_bars <= 0:
            return "no_data"
        if eligible_windows <= 0:
            latest_bar = history.get("latest_bar_timestamp")
            effective_end = history.get("effective_end_at")
            if isinstance(latest_bar, datetime) and isinstance(effective_end, datetime) and latest_bar < effective_end:
                return "missing_future_bars"
            return "replay_window_too_narrow"
        if int(diagnostics.get("observed_candidate_count", 0) or 0) <= 0:
            return "no_signals"
        missing_required_fields = sorted(
            str(item)
            for item in (diagnostics.get("missing_required_fields", []) or [])
            if str(item or "").strip()
        )
        if missing_required_fields:
            return "blocked_by_missing_replay_feature:" + ",".join(missing_required_fields)
        if int(diagnostics.get("generated_signal_count", 0) or 0) <= 0:
            return "filters_too_strict"
        if int(diagnostics.get("generated_proposal_count", 0) or 0) <= 0:
            return "no_signals"
        if int(diagnostics.get("missing_future_bars_count", 0) or 0) > 0:
            return "missing_future_bars"
        data_adequacy = dict(diagnostics.get("data_adequacy", {}) or {})
        exact = str(data_adequacy.get("zero_decision_reason", "") or "").strip()
        return f"other_exact_reason:{exact or 'unknown_zero_decision_reason'}"

    def _asset_class_for_profile(self, profile: StrategyProfile) -> str:
        asset_classes = set(profile.asset_classes)
        if "crypto" in asset_classes and "equity" not in asset_classes:
            return "crypto"
        if "equity" in asset_classes and "crypto" not in asset_classes:
            return "equity"
        return "crypto" if "crypto" in asset_classes else "equity"

    def _default_symbols_for_asset_class(self, *, asset_class: str) -> list[str]:
        symbols = (
            list(getattr(self.config, "discovery_crypto_symbols", ()) or ())
            if asset_class == "crypto"
            else list(getattr(self.config, "discovery_equity_symbols", ()) or ())
        )
        return self._symbol_list(symbols)

    def _symbol_list(self, values: Any) -> list[str]:
        return sorted(
            {
                str(value or "").strip().upper()
                for value in list(values or [])
                if str(value or "").strip()
            }
        )

    def _filter_symbols_for_asset_class(
        self,
        *,
        symbols: list[str],
        asset_class: str,
        default_symbols: list[str],
    ) -> list[str]:
        filtered: list[str] = []
        default_set = {str(symbol).strip().upper() for symbol in default_symbols if str(symbol).strip()}
        for symbol in symbols:
            normalized = str(symbol).strip().upper()
            if not normalized:
                continue
            is_crypto = "/" in normalized
            if asset_class == "crypto":
                if default_set and normalized not in default_set:
                    continue
                if not is_crypto:
                    continue
            elif asset_class == "equity":
                if default_set and normalized not in default_set:
                    continue
                if is_crypto:
                    continue
            if normalized not in filtered:
                filtered.append(normalized)
        if filtered:
            return filtered
        return [str(symbol).strip().upper() for symbol in default_symbols if str(symbol).strip()]

    def _required_bars_per_symbol(
        self,
        *,
        timeframe: str,
        start_at: datetime,
        end_at: datetime,
        lookahead_minutes: int,
        lookback_periods: int,
    ) -> int:
        timeframe_minutes = max(1, _timeframe_to_minutes(timeframe))
        span_minutes = max(
            timeframe_minutes,
            int((end_at - start_at).total_seconds() // 60) + max(0, int(lookahead_minutes or 0)),
        )
        replay_bars = max(1, (span_minutes + timeframe_minutes - 1) // timeframe_minutes)
        return replay_bars + max(0, int(lookback_periods or 0)) + 1

    def _bounded_target_symbols(
        self,
        *,
        asset_class: str,
        timeframe: str,
        start_at: datetime,
        end_at: datetime,
        default_symbols: list[str],
        bounded_diagnosis: bool,
        max_symbols: int | None = None,
        skip_coverage_scan: bool = False,
    ) -> list[str]:
        max_symbols = max(
            1,
            int(
                max_symbols
                or getattr(
                    self.config,
                    "diagnosis_replay_symbol_limit" if bounded_diagnosis else "strategy_variant_research_symbol_limit",
                    12,
                )
                or 12
            ),
        )
        if skip_coverage_scan:
            return [str(symbol).upper() for symbol in default_symbols[:max_symbols]]
        coverage_rows = self.usage_ledger.summarize_historical_bar_coverage(
            asset_class=asset_class,
            symbols=default_symbols,
            timeframes=[timeframe],
        )
        ranked = sorted(
            [
                row for row in coverage_rows
                if self._to_int(row.get("row_count"))
                and isinstance(row.get("latest_bar_timestamp"), datetime)
                and row["latest_bar_timestamp"] >= start_at
                and isinstance(row.get("earliest_bar_timestamp"), datetime)
                and row["earliest_bar_timestamp"] <= end_at
            ],
            key=lambda row: (
                row.get("latest_bar_timestamp"),
                int(row.get("row_count", 0) or 0),
                str(row.get("symbol", "") or ""),
            ),
            reverse=True,
        )
        selected = [str(row.get("symbol", "") or "").upper() for row in ranked[:max_symbols] if str(row.get("symbol", "") or "").strip()]
        return selected or [str(symbol).upper() for symbol in default_symbols[:max_symbols]]

    def _resolve_max_symbols(
        self,
        *,
        max_symbols: int | None,
        bounded_diagnosis: bool,
        smoke_mode: bool,
    ) -> int:
        configured_limit = int(
            getattr(
                self.config,
                "diagnosis_replay_symbol_limit" if bounded_diagnosis else "strategy_variant_research_symbol_limit",
                12,
            )
            or 12
        )
        resolved = max_symbols if max_symbols is not None else configured_limit
        if smoke_mode:
            resolved = min(int(resolved or configured_limit), 1)
        return max(1, int(resolved or 1))

    def _resolve_max_variants(
        self,
        *,
        max_variants: int | None,
        smoke_mode: bool,
    ) -> int | None:
        if max_variants is None and not smoke_mode:
            return None
        resolved = max_variants if max_variants is not None else 1
        if smoke_mode:
            resolved = min(int(resolved or 1), 1)
        return max(1, int(resolved or 1))

    def _runtime_blocked_history(
        self,
        *,
        profile: StrategyProfile,
        timeframe: str,
        requested_start_at: datetime,
        requested_end_at: datetime,
        requested_symbols: list[str],
        runtime_blocker: str,
    ) -> dict[str, Any]:
        return {
            "grouped_by_timestamp": {},
            "bars_by_symbol": {},
            "timestamps_by_symbol": {},
            "eligible_timestamps": [],
            "supported_windows": _supported_checkpoint_windows(
                timeframe=timeframe,
                checkpoint_windows=self.config.shadow_checkpoint_windows,
            ),
            "dataset_id": self._dataset_id(profile=profile, timeframe=timeframe),
            "requested_start_at": requested_start_at,
            "requested_end_at": requested_end_at,
            "effective_end_at": requested_end_at,
            "earliest_bar_timestamp": None,
            "latest_bar_timestamp": None,
            "total_bars": 0,
            "symbols_covered": [],
            "requested_symbols": [str(symbol).upper() for symbol in requested_symbols],
            "requested_symbol_mapping": [
                {
                    "requested_symbol": str(symbol),
                    "normalized_symbol": str(symbol).upper(),
                    "matched_stored_symbol": False,
                }
                for symbol in requested_symbols
            ],
            "runtime_blocked": True,
            "runtime_blocker": runtime_blocker,
        }

    def _persisted_base_strategy_id(
        self,
        *,
        requested_base_strategy_id: str,
        profile: StrategyProfile,
    ) -> str:
        if requested_base_strategy_id:
            return requested_base_strategy_id
        return str(profile.family or profile.strategy_id)

    def _build_data_adequacy(
        self,
        *,
        profile: StrategyProfile,
        timeframe: str,
        history: dict[str, Any],
        generated_signal_count: int,
        generated_proposal_count: int,
        usable_decision_count: int,
    ) -> dict[str, Any]:
        if history.get("runtime_blocked"):
            return {
                "dataset_id": str(history.get("dataset_id", "") or self._dataset_id(profile=profile, timeframe=timeframe)),
                "timeframe": timeframe,
                "days_covered": 0.0,
                "symbols_covered": list(history.get("symbols_covered", []) or []),
                "total_bars": int(history.get("total_bars", 0) or 0),
                "eligible_signal_count": int(generated_signal_count or 0),
                "generated_proposal_count": int(generated_proposal_count or 0),
                "usable_decision_count": int(usable_decision_count or 0),
                "zero_decision_reason": str(history.get("runtime_blocker", "") or "historical_bar_read_timeout"),
                "earliest_bar_timestamp": None,
                "latest_bar_timestamp": None,
            }
        requested_start_at = history.get("requested_start_at")
        requested_end_at = history.get("requested_end_at")
        earliest_bar_timestamp = history.get("earliest_bar_timestamp")
        latest_bar_timestamp = history.get("latest_bar_timestamp")
        symbols_covered = list(history.get("symbols_covered", []) or [])
        requested_symbols = list(history.get("requested_symbols", []) or [])
        total_bars = int(history.get("total_bars", 0) or 0)
        eligible_timestamps = int(len(list(history.get("eligible_timestamps", []) or [])))
        days_covered = 0.0
        if isinstance(earliest_bar_timestamp, datetime) and isinstance(latest_bar_timestamp, datetime):
            days_covered = round(
                max(0.0, (latest_bar_timestamp - earliest_bar_timestamp).total_seconds() / 86400.0),
                6,
            )
        reason = ""
        if usable_decision_count <= 0:
            if not requested_symbols:
                reason = "no_symbols_available"
            elif total_bars <= 0:
                reason = "no_bars_for_timeframe"
            elif "crypto" in set(profile.asset_classes) and isinstance(requested_start_at, datetime) and isinstance(requested_end_at, datetime):
                requested_days = max(1.0, (requested_end_at - requested_start_at).total_seconds() / 86400.0)
                if days_covered < requested_days * 0.8:
                    reason = "insufficient_crypto_history"
            if not reason and generated_signal_count <= 0 and eligible_timestamps > 0:
                reason = "strategy_filters_too_strict"
            if not reason and generated_proposal_count <= 0:
                reason = "no_qualifying_setups_in_window"
            if not reason:
                reason = "unknown_zero_decision_reason"
        return {
            "dataset_id": str(history.get("dataset_id", "") or self._dataset_id(profile=profile, timeframe=timeframe)),
            "timeframe": timeframe,
            "days_covered": days_covered,
            "symbols_covered": symbols_covered,
            "total_bars": total_bars,
            "eligible_signal_count": int(generated_signal_count or 0),
            "generated_proposal_count": int(generated_proposal_count or 0),
            "usable_decision_count": int(usable_decision_count or 0),
            "zero_decision_reason": reason,
            "earliest_bar_timestamp": earliest_bar_timestamp.isoformat() if isinstance(earliest_bar_timestamp, datetime) else None,
            "latest_bar_timestamp": latest_bar_timestamp.isoformat() if isinstance(latest_bar_timestamp, datetime) else None,
        }

    def _replay_window_days_delta(self) -> timedelta:
        return timedelta(days=max(1, self.config.historical_replay_default_days))

    def _build_variant_id(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
        params: dict[str, Any],
    ) -> str:
        digest = hashlib.sha256(json.dumps(params, sort_keys=True).encode("utf-8")).hexdigest()[:12]
        return f"{base_strategy_id}:{profile_id}:{timeframe}:{digest}"

    def _params_hash(self, params: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(params, sort_keys=True).encode("utf-8")).hexdigest()

    def _decision_fingerprint(self, *, proposal: dict[str, Any]) -> str:
        payload = {
            "symbol": str(proposal.get("symbol", "") or ""),
            "source": str(proposal.get("source", "") or ""),
            "entry_price": round(float(proposal.get("entry_price", 0.0) or 0.0), 8),
            "stop_loss_price": round(float(proposal.get("stop_loss_price", 0.0) or 0.0), 8),
            "target_price": round(float(proposal.get("target_price", 0.0) or 0.0), 8),
            "movement_pct": proposal.get("movement_pct"),
            "trade_count": proposal.get("trade_count"),
            "discovery_score": proposal.get("discovery_score"),
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:24]

    def _decision_set_hash(self, fingerprints: list[str]) -> str:
        if not fingerprints:
            return ""
        ordered = sorted(str(item) for item in fingerprints if str(item or "").strip())
        return hashlib.sha256("|".join(ordered).encode("utf-8")).hexdigest()[:24]

    def _research_runtime_summary(
        self,
        *,
        evaluations: list[dict[str, Any]],
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
    ) -> dict[str, Any]:
        if not evaluations:
            return {}
        baseline = dict(evaluations[0] or {})
        best = max(
            evaluations,
            key=lambda item: (
                float(item.get("net_return_after_costs", 0.0) or 0.0),
                float(item.get("win_rate", 0.0) or 0.0),
                int(item.get("sample_size", 0) or 0),
            ),
        )
        raw_payload = dict(baseline.get("raw_json", {}) or baseline.get("raw", {}) or {})
        baseline_diag = dict((raw_payload.get("diagnostics", {}) or {}) )
        replay_coverage = dict(baseline_diag.get("replay_coverage", {}) or {})
        runtime_blocker = str((baseline_diag.get("data_adequacy", {}) or {}).get("zero_decision_reason", "") or "")
        baseline_data_adequacy = dict((baseline_diag.get("data_adequacy", {}) or {}))
        if replay_coverage:
            baseline_data_adequacy["full_available_history_used"] = str(
                replay_coverage.get("full_available_history_used", "") or ""
            )
        symbols_tested = list(baseline.get("symbols_tested", []) or [])
        coverage_symbols_seen = int(baseline_diag.get("bars_symbols_seen", 0) or len(list(baseline_diag.get("symbols_loaded", []) or [])))
        eligible_symbols_after_filters = int(baseline_diag.get("eligible_symbols_after_filters", 0) or len(symbols_tested))
        symbols_processed_for_strategy = len(symbols_tested)
        feature_availability = dict(baseline_diag.get("feature_availability", {}) or {})
        missing_required_fields = sorted(str(item) for item in (baseline_diag.get("missing_required_fields", []) or []) if str(item or "").strip())
        feature_parity_check = dict(baseline_diag.get("feature_parity_check", {}) or {})
        signal_funnel = dict(baseline_diag.get("signal_funnel", {}) or {})
        filter_stage_follow_on_research = self._filter_stage_follow_on_research_summary(
            evaluations=evaluations,
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            baseline_signal_funnel=signal_funnel,
            replay_coverage=replay_coverage,
        )
        eligible_replay_timestamps_count = int(baseline_diag.get("eligible_replay_timestamps_count", 0) or 0)
        observed_candidate_count = int(baseline_diag.get("observed_candidate_count", 0) or 0)
        history_coverage_reason = (
            "coverage_scan_loaded_bars_but_requested_history_window_remained_insufficient"
            if runtime_blocker == "insufficient_crypto_history"
            else (
                "coverage_scan_loaded_bars_for_requested_symbol_universe"
                if int(baseline_diag.get("bars_loaded", 0) or 0) > 0
                else "no_history_coverage_found"
            )
        )
        zero_sample_reason = ""
        if symbols_processed_for_strategy <= 0:
            if missing_required_fields:
                zero_sample_reason = "missing_required_replay_features"
            elif runtime_blocker == "insufficient_crypto_history":
                zero_sample_reason = "coverage_scan_found_bars_but_history_window_was_too_thin_for_range_breakout_replay"
            elif coverage_symbols_seen <= 0:
                zero_sample_reason = "no_bars_for_timeframe"
            elif eligible_symbols_after_filters <= 0:
                zero_sample_reason = "no_symbols_passed_signal_or_setup_filters"
            elif str(signal_funnel.get("first_zero_stage", "") or ""):
                zero_sample_reason = f"signal_funnel_zero_at_{signal_funnel.get('first_zero_stage')}"
            else:
                zero_sample_reason = "no_symbols_had_enough_usable_range_breakout_setups"
        runtime_status = "runtime_blocked" if runtime_blocker == "historical_bar_read_timeout" else "completed"
        no_progress_classification = self._classify_no_progress_runtime(
            runtime_status=runtime_status,
            runtime_blocker=runtime_blocker,
            baseline_sample_size=int(baseline.get("sample_size", 0) or 0),
            best_variant_sample_size=int(best.get("sample_size", 0) or 0),
            data_adequacy=baseline_data_adequacy,
            missing_required_fields=missing_required_fields,
        )
        next_required_action = self._next_required_action_for_no_progress(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            classification=no_progress_classification,
            missing_required_fields=missing_required_fields,
        )
        next_recommended_command = ".venv-mac/bin/python main.py --strategy-portfolio-research-planner"
        if runtime_status == "runtime_blocked":
            if base_strategy_id == "crypto_research.range_breakout" and profile_id == "range_breakout" and timeframe == "15Min":
                next_required_action = "precompute_specific_range_breakout_15Min_replay_cache"
            else:
                next_required_action = "optimise_or_precompute_replay_dataset"
            next_recommended_command = ".venv-mac/bin/python main.py --optimise-or-precompute-replay-dataset"
        elif int(baseline.get("sample_size", 0) or 0) > 0 or int(best.get("sample_size", 0) or 0) > 0:
            next_recommended_command = (
                ".venv-mac/bin/python main.py --diagnose-next-best-strategy "
                f"--base-strategy {base_strategy_id} --profile-id {profile_id} --timeframe {timeframe}"
            )
        no_progress_reason = self._no_progress_reason(
            classification=no_progress_classification,
            runtime_blocker=runtime_blocker,
            missing_required_fields=missing_required_fields,
            eligible_replay_timestamps_count=eligible_replay_timestamps_count,
            observed_candidate_count=observed_candidate_count,
        )
        return {
            "symbols_processed": coverage_symbols_seen,
            "bars_read": int(baseline_diag.get("bars_loaded", 0) or 0),
            "coverage_symbols_seen": coverage_symbols_seen,
            "eligible_symbols_after_filters": eligible_symbols_after_filters,
            "symbols_processed_for_strategy": symbols_processed_for_strategy,
            "zero_sample_reason": zero_sample_reason,
            "history_coverage_reason": history_coverage_reason,
            "variants_evaluated": len(evaluations),
            "baseline_sample_size": int(baseline.get("sample_size", 0) or 0),
            "best_variant_id": str(best.get("variant_id", "") or ""),
            "best_variant_sample_size": int(best.get("sample_size", 0) or 0),
            "best_variant_net_return_after_costs": float(best.get("net_return_after_costs", 0.0) or 0.0),
            "best_variant_win_rate": float(best.get("win_rate", 0.0) or 0.0),
            "best_variant_drawdown": best.get("drawdown"),
            "runtime_status": runtime_status,
            "runtime_blocker": runtime_blocker,
            "replay_coverage": replay_coverage,
            "full_available_history_used": str(replay_coverage.get("full_available_history_used", "") or ""),
            "coverage_status": str(replay_coverage.get("coverage_status", "") or ""),
            "coverage_unproven_reason": str(replay_coverage.get("if_no_exact_reason", "") or ""),
            "needs_full_history_replay": str(replay_coverage.get("needs_full_history_replay", "") or ""),
            "needs_replay_after_dataset_precompute": str(
                baseline_diag.get("needs_replay_after_dataset_precompute", "") or ""
            ),
            "zero_outcome_reason": str(replay_coverage.get("zero_outcome_reason", "") or ""),
            "no_progress_classification": no_progress_classification,
            "no_progress_reason": no_progress_reason,
            "next_required_action": next_required_action,
            "next_recommended_command": next_recommended_command,
            "missing_required_fields": missing_required_fields,
            "feature_availability": feature_availability,
            "feature_parity_check": feature_parity_check,
            "signal_funnel": signal_funnel,
            "filter_stage_follow_on_research": filter_stage_follow_on_research,
            "eligible_replay_timestamps_count": eligible_replay_timestamps_count,
            "observed_candidate_count": observed_candidate_count,
        }

    def _required_fields_for_profile(self, profile: StrategyProfile) -> set[str]:
        if profile.profile_id == "liquidation_wick_reclaim" or profile.profile_id.startswith("liquidation_wick_reclaim_"):
            return {
                "asset_class",
                "movement_pct",
                "discovery_score",
                "trade_count",
                "close_price",
                "volume",
                "open_price",
                "high_price",
                "low_price",
                "technical_context_ready",
                "volume_ratio_20",
                "atr_pct_20",
                "vwap",
            }
        return set()

    def _filter_stage_follow_on_research_summary(
        self,
        *,
        evaluations: list[dict[str, Any]],
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
        baseline_signal_funnel: dict[str, Any],
        replay_coverage: dict[str, Any],
    ) -> dict[str, Any]:
        first_zero_stage = str(baseline_signal_funnel.get("first_zero_stage", "") or "")
        if (
            base_strategy_id != "crypto_research.liquidation_wick_reclaim"
            or first_zero_stage != "reclaim_condition"
        ):
            return {
                "triggered": "no",
                "reason": first_zero_stage or "no_filter_stage_zero",
            }
        min_sample = int(getattr(self.config, "research_min_proposals", 1) or 1)
        follow_on_rows: list[dict[str, Any]] = []
        for evaluation in evaluations:
            raw_payload = dict(evaluation.get("raw_json", {}) or evaluation.get("raw", {}) or {})
            generation_reason = str(raw_payload.get("generation_reason", "") or "")
            params = dict(raw_payload.get("params_json", {}) or {})
            if not self._is_reclaim_relaxation_variant(generation_reason=generation_reason, params=params):
                continue
            diagnostics = dict(raw_payload.get("diagnostics", {}) or {})
            variant_funnel = dict(diagnostics.get("signal_funnel", {}) or {})
            follow_on_rows.append(
                {
                    "variant_id": str(evaluation.get("variant_id", "") or raw_payload.get("variant_id", "") or ""),
                    "generation_reason": generation_reason,
                    "sample_size": int(evaluation.get("sample_size", 0) or 0),
                    "full_available_history_used": str(
                        (dict(diagnostics.get("replay_coverage", {}) or replay_coverage)).get(
                            "full_available_history_used",
                            "",
                        )
                        or ""
                    ),
                    "first_zero_stage": str(variant_funnel.get("first_zero_stage", "") or ""),
                    "final_replay_candidates": int(variant_funnel.get("final_replay_candidates", 0) or 0),
                    "params_json": params,
                }
            )
        full_history_rows = [
            row for row in follow_on_rows
            if str(row.get("full_available_history_used", "") or "") in {"", "yes"}
        ]
        max_sample = max([int(row.get("sample_size", 0) or 0) for row in follow_on_rows] or [0])
        if any(int(row.get("sample_size", 0) or 0) > 0 for row in follow_on_rows):
            health = "reclaim_relaxation_found_replay_candidates"
        elif follow_on_rows and len(full_history_rows) == len(follow_on_rows):
            health = "template_too_sparse_or_reclaim_definition_invalid"
        else:
            health = "reclaim_relaxation_grid_required_before_family_rejection"
        if 0 < max_sample < min_sample and follow_on_rows and len(full_history_rows) == len(follow_on_rows):
            health = "template_too_sparse_or_reclaim_definition_invalid"
        return {
            "triggered": "yes",
            "zero_stage": first_zero_stage,
            "specific_blocker": "body_reclaim_below_min",
            "follow_on_variants_evaluated": len(follow_on_rows),
            "follow_on_variants": follow_on_rows,
            "max_follow_on_sample_size": max_sample,
            "research_min_proposals": min_sample,
            "template_health_result": health,
            "optional_timeframe_variants": self._optional_liquidation_wick_timeframe_follow_ons(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                current_timeframe=timeframe,
            ),
        }

    def _is_reclaim_relaxation_variant(
        self,
        *,
        generation_reason: str,
        params: dict[str, Any],
    ) -> bool:
        if generation_reason.startswith("reclaim_"):
            return True
        if str(params.get("reclaim_mode", "") or ""):
            return True
        return "min_body_reclaim_ratio" in params and float(params.get("min_body_reclaim_ratio", 1.0) or 1.0) < 0.55

    def _optional_liquidation_wick_timeframe_follow_ons(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        current_timeframe: str,
    ) -> list[dict[str, Any]]:
        if base_strategy_id != "crypto_research.liquidation_wick_reclaim":
            return []
        variants: list[dict[str, Any]] = []
        try:
            profile = self._resolve_profile(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=current_timeframe,
            )
            symbols = self._default_symbols_for_asset_class(
                asset_class=self._asset_class_for_profile(profile)
            )
            for timeframe in ("15Min", "4Hour"):
                if timeframe == current_timeframe:
                    continue
                coverage = self._available_historical_coverage(
                    asset_class=self._asset_class_for_profile(profile),
                    timeframe=timeframe,
                    symbols=symbols,
                )
                available_rows = int(coverage.get("available_rows", 0) or 0)
                variants.append(
                    {
                        "timeframe": timeframe,
                        "data_exists": "yes" if available_rows > 0 else "no",
                        "available_rows": available_rows,
                        "recommended_command": (
                            ".venv-mac/bin/python main.py --run-strategy-variant-research "
                            f"--base-strategy {base_strategy_id} --profile-id {profile_id} "
                            f"--timeframe {timeframe} --max-runtime-seconds 300 --json"
                        )
                        if available_rows > 0
                        else "",
                    }
                )
        except Exception as exc:
            variants.append(
                {
                    "timeframe": "15Min,4Hour",
                    "data_exists": "unknown",
                    "available_rows": 0,
                    "reason": f"{type(exc).__name__}: {exc}",
                }
            )
        return variants

    def _add_next_bar_replay_context(
        self,
        *,
        candidates: list[dict[str, Any]],
        bars_by_symbol: dict[tuple[str, str], list[dict[str, Any]]],
        timestamps_by_symbol: dict[tuple[str, str], list[datetime]],
        replay_timestamp: datetime,
    ) -> list[dict[str, Any]]:
        enriched: list[dict[str, Any]] = []
        for candidate in candidates:
            source = str(candidate.get("source", "") or "").strip()
            symbol = str(candidate.get("symbol", "") or "").upper()
            symbol_key = (source, symbol)
            symbol_history = list(bars_by_symbol.get(symbol_key, []) or [])
            symbol_timestamps = list(timestamps_by_symbol.get(symbol_key, []) or [])
            next_bar: dict[str, Any] | None = None
            if symbol_history and symbol_timestamps:
                next_index = bisect_left(symbol_timestamps, replay_timestamp)
                if next_index < len(symbol_timestamps) and symbol_timestamps[next_index] == replay_timestamp:
                    next_index += 1
                if next_index < len(symbol_history):
                    next_bar = dict(symbol_history[next_index] or {})
            if not next_bar:
                enriched.append(dict(candidate))
                continue
            enriched.append(
                {
                    **candidate,
                    "next_bar_timestamp": self._iso_or_none(next_bar.get("bar_timestamp")),
                    "next_bar_open_price": self._to_float(next_bar.get("open_price")),
                    "next_bar_high_price": self._to_float(next_bar.get("high_price")),
                    "next_bar_low_price": self._to_float(next_bar.get("low_price")),
                    "next_bar_close_price": self._to_float(next_bar.get("close_price")),
                    "next_bar_vwap": self._to_float(next_bar.get("vwap")),
                }
            )
        return enriched

    def _required_feature_definitions_for_profile(self, profile: StrategyProfile) -> list[dict[str, str]]:
        if profile.profile_id == "liquidation_wick_reclaim" or profile.profile_id.startswith("liquidation_wick_reclaim_"):
            return [
                {"feature": "asset_class", "stage": "common_crypto_gate", "reason": "limits replay to crypto candidates"},
                {"feature": "movement_pct", "stage": "initial_wick_liquidation_condition", "reason": "measures negative liquidation flush size"},
                {"feature": "discovery_score", "stage": "common_crypto_gate", "reason": "minimum discovery evidence gate"},
                {"feature": "trade_count", "stage": "common_crypto_gate", "reason": "minimum trade-count liquidity gate"},
                {"feature": "close_price", "stage": "common_crypto_gate", "reason": "entry price and VWAP gap reference"},
                {"feature": "volume", "stage": "common_crypto_gate", "reason": "GBP volume fallback and VWAP reconstruction input"},
                {"feature": "open_price", "stage": "initial_wick_liquidation_condition", "reason": "lower-wick and reclaim geometry"},
                {"feature": "high_price", "stage": "reclaim_condition", "reason": "close-to-high reclaim ratio"},
                {"feature": "low_price", "stage": "initial_wick_liquidation_condition", "reason": "flush low, lower wick, and body reclaim"},
                {"feature": "technical_context_ready", "stage": "feature_rows_available", "reason": "confirms ATR and volume lookback features are ready"},
                {"feature": "volume_ratio_20", "stage": "volume_vwap_atr_filters", "reason": "20-bar relative-volume participation filter"},
                {"feature": "atr_pct_20", "stage": "volume_vwap_atr_filters", "reason": "20-bar volatility envelope filter"},
                {"feature": "vwap", "stage": "volume_vwap_atr_filters", "reason": "close must reclaim near VWAP"},
            ]
        return []

    def _optional_feature_definitions_for_profile(self, profile: StrategyProfile) -> list[dict[str, str]]:
        if profile.profile_id == "liquidation_wick_reclaim" or profile.profile_id.startswith("liquidation_wick_reclaim_"):
            return [
                {"feature": "volume_gbp", "stage": "common_crypto_gate", "reason": "used when present; otherwise derived from close_price_gbp and volume"},
                {"feature": "close_price_gbp", "stage": "common_crypto_gate", "reason": "used to derive GBP volume when stored volume_gbp is absent"},
                {"feature": "spread_pct", "stage": "common_crypto_gate", "reason": "checked only when present"},
                {"feature": "vwap_source", "stage": "feature_rows_available", "reason": "audits whether VWAP was stored or replay-computed"},
            ]
        return []

    def _empty_feature_parity_check(
        self,
        *,
        profile: StrategyProfile,
        timeframe: str,
        required_fields: set[str],
    ) -> dict[str, Any]:
        return {
            "strategy_id": profile.strategy_id,
            "profile_id": profile.profile_id,
            "timeframe": timeframe,
            "required_features": self._required_feature_definitions_for_profile(profile),
            "optional_features_used": self._optional_feature_definitions_for_profile(profile),
            "available_features": [],
            "missing_features": [],
            "partial_missing_features": [],
            "feature_availability": {field: False for field in sorted(required_fields)},
            "feature_coverage_per_symbol": {},
            "rows_checked": 0,
            "rows_with_all_required_features": 0,
            "vwap_rows_stored": 0,
            "vwap_rows_computed": 0,
            "missing_features_caused_zero_setups": "no",
        }

    def _update_feature_parity_check(
        self,
        *,
        feature_parity: dict[str, Any],
        required_fields: set[str],
        candidates: list[dict[str, Any]],
    ) -> None:
        if not candidates or not required_fields:
            return
        per_symbol = dict(feature_parity.get("feature_coverage_per_symbol", {}) or {})
        availability = dict(feature_parity.get("feature_availability", {}) or {})
        for candidate in candidates:
            symbol = str(candidate.get("symbol", "") or "").upper() or "-"
            symbol_stats = dict(per_symbol.get(symbol, {}) or {})
            symbol_stats["rows_checked"] = int(symbol_stats.get("rows_checked", 0) or 0) + 1
            fields = dict(symbol_stats.get("features", {}) or {})
            row_has_all = True
            for field in sorted(required_fields):
                value = candidate.get(field)
                present = value not in (None, "") and not (field == "technical_context_ready" and not bool(value))
                if present:
                    availability[field] = True
                else:
                    row_has_all = False
                field_stats = dict(fields.get(field, {}) or {})
                field_stats["available_rows"] = int(field_stats.get("available_rows", 0) or 0) + (1 if present else 0)
                field_stats["missing_rows"] = int(field_stats.get("missing_rows", 0) or 0) + (0 if present else 1)
                fields[field] = field_stats
            if row_has_all:
                symbol_stats["rows_with_all_required_features"] = int(symbol_stats.get("rows_with_all_required_features", 0) or 0) + 1
                feature_parity["rows_with_all_required_features"] = int(feature_parity.get("rows_with_all_required_features", 0) or 0) + 1
            vwap_source = str(candidate.get("vwap_source", "") or "")
            if vwap_source == "stored":
                feature_parity["vwap_rows_stored"] = int(feature_parity.get("vwap_rows_stored", 0) or 0) + 1
            elif vwap_source == "computed_session_typical_price_volume":
                feature_parity["vwap_rows_computed"] = int(feature_parity.get("vwap_rows_computed", 0) or 0) + 1
            symbol_stats["features"] = fields
            per_symbol[symbol] = symbol_stats
            feature_parity["rows_checked"] = int(feature_parity.get("rows_checked", 0) or 0) + 1
        feature_parity["feature_availability"] = availability
        feature_parity["feature_coverage_per_symbol"] = per_symbol

    def _finalize_feature_parity_check(
        self,
        *,
        feature_parity: dict[str, Any],
        observed_candidate_count: int,
        generated_signal_count: int,
    ) -> dict[str, Any]:
        finalized = dict(feature_parity)
        availability = dict(finalized.get("feature_availability", {}) or {})
        available_features = sorted(field for field, available in availability.items() if bool(available))
        missing_features = sorted(field for field, available in availability.items() if not bool(available))
        partial_missing_features: list[str] = []
        per_symbol = dict(finalized.get("feature_coverage_per_symbol", {}) or {})
        for symbol, symbol_stats_raw in list(per_symbol.items()):
            symbol_stats = dict(symbol_stats_raw or {})
            rows_checked = int(symbol_stats.get("rows_checked", 0) or 0)
            fields = dict(symbol_stats.get("features", {}) or {})
            for field, field_stats_raw in list(fields.items()):
                field_stats = dict(field_stats_raw or {})
                available_rows = int(field_stats.get("available_rows", 0) or 0)
                missing_rows = int(field_stats.get("missing_rows", 0) or 0)
                total_rows = available_rows + missing_rows
                if missing_rows > 0 and available_rows > 0 and field not in partial_missing_features:
                    partial_missing_features.append(field)
                field_stats["coverage_pct"] = round((available_rows / total_rows) * 100.0, 6) if total_rows > 0 else 0.0
                fields[field] = field_stats
            symbol_stats["features"] = fields
            symbol_stats["all_required_features_coverage_pct"] = round(
                (int(symbol_stats.get("rows_with_all_required_features", 0) or 0) / rows_checked) * 100.0,
                6,
            ) if rows_checked > 0 else 0.0
            per_symbol[symbol] = symbol_stats
        finalized["available_features"] = available_features
        finalized["missing_features"] = missing_features
        finalized["partial_missing_features"] = sorted(partial_missing_features)
        finalized["feature_coverage_per_symbol"] = per_symbol
        finalized["missing_features_caused_zero_setups"] = (
            "yes"
            if int(observed_candidate_count or 0) > 0
            and int(generated_signal_count or 0) <= 0
            and bool(missing_features)
            else "no"
        )
        return finalized

    def _empty_signal_funnel(self, *, bars_loaded: int) -> dict[str, Any]:
        return {
            "bars_loaded": int(bars_loaded or 0),
            "feature_rows_available": 0,
            "initial_wick_liquidation_condition": 0,
            "reclaim_condition": 0,
            "volume_vwap_atr_filters": 0,
            "final_replay_candidates": 0,
            "first_zero_stage": "",
            "stage_rejection_counts": {},
            "_initial_condition_values": [],
        }

    def _update_liquidation_wick_signal_funnel(
        self,
        *,
        profile: StrategyProfile,
        signal_funnel: dict[str, Any],
        candidates: list[dict[str, Any]],
    ) -> None:
        if not (
            profile.profile_id == "liquidation_wick_reclaim"
            or profile.profile_id.startswith("liquidation_wick_reclaim_")
        ):
            return
        rejection_counts = dict(signal_funnel.get("stage_rejection_counts", {}) or {})
        for candidate in candidates:
            stage = self._liquidation_wick_candidate_stage(profile=profile, candidate=candidate)
            for passed_stage in stage.get("passed_stages", []):
                signal_funnel[passed_stage] = int(signal_funnel.get(passed_stage, 0) or 0) + 1
            if "initial_wick_liquidation_condition" in list(stage.get("passed_stages", []) or []):
                values = list(signal_funnel.get("_initial_condition_values", []) or [])
                values.append(dict(stage.get("initial_condition_metrics", {}) or {}))
                signal_funnel["_initial_condition_values"] = values
            rejection = str(stage.get("rejection", "") or "")
            if rejection:
                rejection_counts[rejection] = int(rejection_counts.get(rejection, 0) or 0) + 1
        signal_funnel["stage_rejection_counts"] = rejection_counts

    def _liquidation_wick_candidate_stage(
        self,
        *,
        profile: StrategyProfile,
        candidate: dict[str, Any],
    ) -> dict[str, Any]:
        passed: list[str] = []
        required_fields = self._required_fields_for_profile(profile)
        if any(candidate.get(field) in (None, "") for field in required_fields):
            missing = sorted(field for field in required_fields if candidate.get(field) in (None, ""))
            return {"passed_stages": passed, "rejection": "missing_required_features:" + ",".join(missing)}
        if not bool(candidate.get("technical_context_ready")):
            return {"passed_stages": passed, "rejection": "technical_context_not_ready"}
        passed.append("feature_rows_available")

        movement_pct = self._to_float(candidate.get("movement_pct"))
        discovery_score = self._to_float(candidate.get("discovery_score")) or 0.0
        trade_count = self._to_int(candidate.get("trade_count")) or 0
        entry_price = self._to_float(candidate.get("close_price"))
        volume = self._to_int(candidate.get("volume"))
        volume_gbp = self._to_float(candidate.get("volume_gbp"))
        entry_price_gbp = self._to_float(candidate.get("close_price_gbp"))
        if volume_gbp is None and entry_price_gbp is not None and volume is not None:
            volume_gbp = entry_price_gbp * volume
        spread_pct = self._to_float(candidate.get("spread_pct"))
        if str(candidate.get("asset_class", "") or "").lower() not in set(profile.asset_classes):
            return {"passed_stages": passed, "rejection": "asset_class_not_allowed"}
        if movement_pct is None:
            return {"passed_stages": passed, "rejection": "missing_movement"}
        if discovery_score < float(profile.parameters["min_discovery_score"]):
            return {"passed_stages": passed, "rejection": "discovery_below_min"}
        if trade_count < int(profile.parameters["min_trade_count"]):
            return {"passed_stages": passed, "rejection": "trade_count_below_min"}
        if entry_price is None or entry_price <= 0:
            return {"passed_stages": passed, "rejection": "missing_entry_price"}
        if float(profile.parameters["min_volume_gbp"]) > 0 and (
            volume_gbp is None or volume_gbp < float(profile.parameters["min_volume_gbp"])
        ):
            return {"passed_stages": passed, "rejection": "volume_gbp_below_min"}
        if spread_pct is not None and spread_pct > float(profile.parameters["max_spread_pct"]):
            return {"passed_stages": passed, "rejection": "spread_above_max"}
        if movement_pct >= 0:
            return {"passed_stages": passed, "rejection": "flush_not_negative"}
        flush_pct = abs(movement_pct)
        if flush_pct < float(profile.parameters["min_flush_pct"]):
            return {"passed_stages": passed, "rejection": "flush_below_min"}
        if flush_pct > float(profile.parameters["max_flush_pct"]):
            return {"passed_stages": passed, "rejection": "flush_above_max"}
        open_price = self._to_float(candidate.get("open_price"))
        high_price = self._to_float(candidate.get("high_price"))
        low_price = self._to_float(candidate.get("low_price"))
        if None in {open_price, high_price, low_price, entry_price}:
            return {"passed_stages": passed, "rejection": "missing_bar_shape_inputs"}
        bar_range = max(float(high_price) - float(low_price), 0.0)
        if bar_range <= 0.0:
            return {"passed_stages": passed, "rejection": "bar_range_not_positive"}
        lower_wick = min(float(open_price), float(entry_price)) - float(low_price)
        if lower_wick <= 0:
            return {"passed_stages": passed, "rejection": "lower_wick_missing"}
        passed.append("initial_wick_liquidation_condition")

        reclaim = float(entry_price) - float(low_price)
        close_to_high = float(high_price) - float(entry_price)
        body_reclaim_ratio = reclaim / bar_range
        close_reclaim_ratio = reclaim / max(abs(float(open_price) - float(low_price)), 1e-12)
        close_to_high_ratio = 1.0 - (close_to_high / bar_range)
        atr_pct = self._to_float(candidate.get("atr_pct_20"))
        volume_ratio = self._to_float(candidate.get("volume_ratio_20"))
        vwap = self._to_float(candidate.get("vwap"))
        initial_metrics = {
            "body_reclaim_ratio": body_reclaim_ratio,
            "close_reclaim_ratio": close_reclaim_ratio,
            "lower_wick_pct": (lower_wick / float(entry_price)) * 100.0 if entry_price else None,
            "atr_pct_20": atr_pct,
            "volume_ratio_20": volume_ratio,
            "distance_from_vwap_pct": (
                ((float(entry_price) - float(vwap)) / float(entry_price)) * 100.0
                if vwap is not None and entry_price
                else None
            ),
        }
        next_bar_close_for_distribution = self._to_float(candidate.get("next_bar_close_price"))
        if next_bar_close_for_distribution is not None:
            initial_metrics["next_bar_body_reclaim_ratio"] = (
                float(next_bar_close_for_distribution) - float(low_price)
            ) / bar_range
        reclaim_mode = str(profile.parameters.get("reclaim_mode", "body_reclaim") or "body_reclaim")
        entry_price_for_filters = entry_price
        if reclaim_mode == "close_price_reclaim":
            min_close_reclaim_ratio = float(profile.parameters.get("min_close_reclaim_ratio", 0.5) or 0.5)
            if close_reclaim_ratio < min_close_reclaim_ratio:
                return {
                    "passed_stages": passed,
                    "rejection": "close_reclaim_below_min",
                    "initial_condition_metrics": initial_metrics,
                }
        elif reclaim_mode == "partial_reclaim":
            min_partial_reclaim_ratio = float(
                profile.parameters.get(
                    "min_partial_reclaim_ratio",
                    profile.parameters.get("min_body_reclaim_ratio", 0.35),
                )
                or 0.35
            )
            if body_reclaim_ratio < min_partial_reclaim_ratio:
                return {
                    "passed_stages": passed,
                    "rejection": "partial_reclaim_below_min",
                    "initial_condition_metrics": initial_metrics,
                }
        elif reclaim_mode == "wick_midpoint_reclaim":
            wick_midpoint_price = float(low_price) + max(float(open_price) - float(low_price), 0.0) * 0.5
            if float(entry_price) < wick_midpoint_price:
                return {
                    "passed_stages": passed,
                    "rejection": "wick_midpoint_reclaim_missing",
                    "initial_condition_metrics": initial_metrics,
                }
        elif reclaim_mode == "next_bar_reclaim":
            next_bar_close = self._to_float(candidate.get("next_bar_close_price"))
            if next_bar_close is None:
                return {
                    "passed_stages": passed,
                    "rejection": "next_bar_reclaim_missing_future_bar",
                    "initial_condition_metrics": initial_metrics,
                }
            next_bar_body_reclaim_ratio = (float(next_bar_close) - float(low_price)) / bar_range
            min_next_bar_reclaim_ratio = float(
                profile.parameters.get(
                    "min_next_bar_reclaim_ratio",
                    profile.parameters.get("min_body_reclaim_ratio", 0.45),
                )
                or 0.45
            )
            if next_bar_body_reclaim_ratio < min_next_bar_reclaim_ratio:
                return {
                    "passed_stages": passed,
                    "rejection": "next_bar_reclaim_below_min",
                    "initial_condition_metrics": initial_metrics,
                }
            entry_price_for_filters = next_bar_close
        else:
            if body_reclaim_ratio < float(profile.parameters["min_body_reclaim_ratio"]):
                return {
                    "passed_stages": passed,
                    "rejection": "body_reclaim_below_min",
                    "initial_condition_metrics": initial_metrics,
                }
            if close_to_high_ratio < float(profile.parameters["min_close_to_high_ratio"]):
                return {
                    "passed_stages": passed,
                    "rejection": "close_to_high_below_min",
                    "initial_condition_metrics": initial_metrics,
                }
        passed.append("reclaim_condition")

        if volume_ratio is None or volume_ratio < float(profile.parameters["min_volume_ratio"]):
            return {"passed_stages": passed, "rejection": "volume_ratio_below_min", "initial_condition_metrics": initial_metrics}
        if atr_pct is None or atr_pct < float(profile.parameters["min_atr_pct"]):
            return {"passed_stages": passed, "rejection": "atr_below_min", "initial_condition_metrics": initial_metrics}
        if atr_pct > float(profile.parameters["max_atr_pct"]):
            return {"passed_stages": passed, "rejection": "atr_above_max", "initial_condition_metrics": initial_metrics}
        if vwap is None:
            return {"passed_stages": passed, "rejection": "missing_vwap", "initial_condition_metrics": initial_metrics}
        vwap_gap_pct = ((float(vwap) - float(entry_price_for_filters)) / float(entry_price_for_filters)) * 100.0
        if vwap_gap_pct > float(profile.parameters["max_close_below_vwap_pct"]):
            return {"passed_stages": passed, "rejection": "close_below_vwap_limit", "initial_condition_metrics": initial_metrics}
        passed.append("volume_vwap_atr_filters")

        signal_score = round(
            min(
                100.0,
                (flush_pct * 26.0)
                + (body_reclaim_ratio * 22.0)
                + (close_to_high_ratio * 18.0)
                + (discovery_score * 6.5)
                + (volume_ratio * 7.0),
            ),
            6,
        )
        if signal_score < profile.min_signal_score:
            return {"passed_stages": passed, "rejection": "score_below_min", "initial_condition_metrics": initial_metrics}
        return {"passed_stages": passed, "rejection": "", "initial_condition_metrics": initial_metrics}

    def _first_zero_signal_funnel_stage(self, signal_funnel: dict[str, Any]) -> str:
        stages = [
            "feature_rows_available",
            "initial_wick_liquidation_condition",
            "reclaim_condition",
            "volume_vwap_atr_filters",
            "final_replay_candidates",
        ]
        previous_count = int(signal_funnel.get("bars_loaded", 0) or 0)
        for stage in stages:
            count = int(signal_funnel.get(stage, 0) or 0)
            if previous_count > 0 and count <= 0:
                return stage
            previous_count = count
        return ""

    def _specific_zero_stage_blocker(self, signal_funnel: dict[str, Any]) -> str:
        first_zero_stage = str(signal_funnel.get("first_zero_stage", "") or "")
        rejection_counts = dict(signal_funnel.get("stage_rejection_counts", {}) or {})
        blockers_by_stage = {
            "feature_rows_available": {
                "missing_required_features",
                "technical_context_not_ready",
                "asset_class_not_allowed",
            },
            "initial_wick_liquidation_condition": {
                "discovery_below_min",
                "trade_count_below_min",
                "volume_gbp_below_min",
                "flush_not_negative",
                "flush_below_min",
                "flush_above_max",
                "missing_bar_shape_inputs",
                "bar_range_not_positive",
                "lower_wick_missing",
            },
            "reclaim_condition": {
                "body_reclaim_below_min",
                "close_to_high_below_min",
                "close_reclaim_below_min",
                "partial_reclaim_below_min",
                "wick_midpoint_reclaim_missing",
                "next_bar_reclaim_missing_future_bar",
                "next_bar_reclaim_below_min",
            },
            "volume_vwap_atr_filters": {
                "volume_ratio_below_min",
                "atr_below_min",
                "atr_above_max",
                "missing_vwap",
                "close_below_vwap_limit",
            },
            "final_replay_candidates": {"score_below_min"},
        }
        allowed = blockers_by_stage.get(first_zero_stage, set())
        matching: list[tuple[int, str]] = []
        for reason, count in rejection_counts.items():
            reason_text = str(reason or "")
            if reason_text in allowed or any(reason_text.startswith(f"{prefix}:") for prefix in allowed):
                matching.append((int(count or 0), reason_text))
        if not matching:
            return ""
        matching.sort(key=lambda item: (-item[0], item[1]))
        return matching[0][1]

    def _summarize_initial_condition_distribution(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        body_thresholds = [0.2, 0.3, 0.35, 0.4, 0.45, 0.5]
        close_thresholds = [0.5, 0.75, 1.0]
        next_bar_thresholds = [0.3, 0.4, 0.45, 0.5]
        return {
            "rows": len(rows),
            "body_reclaim_ratio": self._distribution_summary(
                [self._to_float(row.get("body_reclaim_ratio")) for row in rows]
            ),
            "close_reclaim_ratio": self._distribution_summary(
                [self._to_float(row.get("close_reclaim_ratio")) for row in rows]
            ),
            "lower_wick_pct": self._distribution_summary(
                [self._to_float(row.get("lower_wick_pct")) for row in rows]
            ),
            "atr_pct_20": self._distribution_summary(
                [self._to_float(row.get("atr_pct_20")) for row in rows]
            ),
            "volume_ratio_20": self._distribution_summary(
                [self._to_float(row.get("volume_ratio_20")) for row in rows]
            ),
            "distance_from_vwap_pct": self._distribution_summary(
                [self._to_float(row.get("distance_from_vwap_pct")) for row in rows]
            ),
            "next_bar_body_reclaim_ratio": self._distribution_summary(
                [self._to_float(row.get("next_bar_body_reclaim_ratio")) for row in rows]
            ),
            "relaxed_threshold_pass_counts": {
                **{
                    f"body_reclaim_ratio>={threshold}": sum(
                        1
                        for row in rows
                        if (self._to_float(row.get("body_reclaim_ratio")) is not None)
                        and float(self._to_float(row.get("body_reclaim_ratio")) or 0.0) >= threshold
                    )
                    for threshold in body_thresholds
                },
                **{
                    f"close_reclaim_ratio>={threshold}": sum(
                        1
                        for row in rows
                        if (self._to_float(row.get("close_reclaim_ratio")) is not None)
                        and float(self._to_float(row.get("close_reclaim_ratio")) or 0.0) >= threshold
                    )
                    for threshold in close_thresholds
                },
                **{
                    f"next_bar_body_reclaim_ratio>={threshold}": sum(
                        1
                        for row in rows
                        if (self._to_float(row.get("next_bar_body_reclaim_ratio")) is not None)
                        and float(self._to_float(row.get("next_bar_body_reclaim_ratio")) or 0.0) >= threshold
                    )
                    for threshold in next_bar_thresholds
                },
            },
        }

    def _distribution_summary(self, values: list[float | None]) -> dict[str, Any]:
        cleaned = sorted(float(value) for value in values if value is not None)
        if not cleaned:
            return {"count": 0, "min": None, "median": None, "max": None}
        return {
            "count": len(cleaned),
            "min": round(cleaned[0], 6),
            "median": round(float(median(cleaned)), 6),
            "max": round(cleaned[-1], 6),
        }

    def _bars_available_per_symbol(
        self,
        *,
        history: dict[str, Any],
        requested_symbols: list[str],
    ) -> dict[str, dict[str, Any]]:
        requested_start_at = history.get("requested_start_at")
        requested_end_at = history.get("requested_end_at")
        summary: dict[str, dict[str, Any]] = {}
        for symbol in requested_symbols:
            normalized_symbol = str(symbol or "").upper()
            symbol_bars: list[dict[str, Any]] = []
            for (source, seen_symbol), rows in dict(history.get("bars_by_symbol", {}) or {}).items():
                if str(seen_symbol or "").upper() != normalized_symbol:
                    continue
                symbol_bars.extend(list(rows or []))
            ordered = sorted(
                [
                    row for row in symbol_bars
                    if isinstance(row.get("bar_timestamp"), datetime)
                ],
                key=lambda row: row["bar_timestamp"],
            )
            replay_rows = [
                row
                for row in ordered
                if isinstance(requested_start_at, datetime)
                and isinstance(requested_end_at, datetime)
                and requested_start_at <= row["bar_timestamp"] < requested_end_at
            ]
            summary[normalized_symbol] = {
                "bars_in_effective_window": len(ordered),
                "bars_in_replay_window": len(replay_rows),
                "earliest_bar_timestamp": self._iso_or_none(ordered[0].get("bar_timestamp") if ordered else None),
                "latest_bar_timestamp": self._iso_or_none(ordered[-1].get("bar_timestamp") if ordered else None),
            }
        return summary

    def _rejection_reason_by_symbol(
        self,
        rejection_events: list[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        counts: dict[str, dict[str, int]] = defaultdict(dict)
        for event in rejection_events:
            symbol = str(event.get("symbol", "") or "").upper().strip()
            reason = str(event.get("reason", "") or "").strip()
            if not symbol or not reason:
                continue
            counts[symbol][reason] = counts[symbol].get(reason, 0) + 1
        summary: dict[str, dict[str, Any]] = {}
        for symbol, reason_counts in counts.items():
            top_reason, top_count = max(
                reason_counts.items(),
                key=lambda item: (int(item[1]), item[0]),
            )
            summary[symbol] = {
                "top_reason": top_reason,
                "top_reason_count": int(top_count),
                "all_reasons": [
                    {"reason": reason, "count": int(count)}
                    for reason, count in sorted(
                        reason_counts.items(),
                        key=lambda item: (-int(item[1]), item[0]),
                    )
                ],
            }
        return summary

    def _iso_or_none(self, value: Any) -> str | None:
        if isinstance(value, datetime):
            return value.isoformat()
        return None

    def _empty_feature_availability(self) -> dict[str, bool]:
        return {
            "vwap": False,
            "movement_pct": False,
            "volume_ratio_20": False,
            "atr_pct_20": False,
        }

    def _update_feature_observability(
        self,
        *,
        feature_availability: dict[str, bool],
        missing_required_fields: set[str],
        required_fields: set[str],
        candidates: list[dict[str, Any]],
    ) -> None:
        if not candidates:
            return
        for candidate in candidates:
            for field_name in tuple(feature_availability.keys()):
                if candidate.get(field_name) not in (None, ""):
                    feature_availability[field_name] = True
            for field_name in required_fields:
                if candidate.get(field_name) in (None, ""):
                    missing_required_fields.add(field_name)

    def _classify_no_progress_runtime(
        self,
        *,
        runtime_status: str,
        runtime_blocker: str,
        baseline_sample_size: int,
        best_variant_sample_size: int,
        data_adequacy: dict[str, Any],
        missing_required_fields: list[str],
    ) -> str:
        if runtime_status == "runtime_blocked":
            return "runtime_blocked"
        if str(data_adequacy.get("full_available_history_used", "") or "") == "no":
            return "coverage_unproven"
        if baseline_sample_size > 0 or best_variant_sample_size > 0:
            return "variant_research_not_consumed"
        if missing_required_fields:
            return "missing_required_features"
        zero_decision_reason = str(data_adequacy.get("zero_decision_reason", "") or runtime_blocker)
        if zero_decision_reason in {
            "insufficient_crypto_history",
            "insufficient_history",
            "insufficient_market_history",
            "no_bars_for_timeframe",
            "no_symbols_available",
        }:
            return "insufficient_history"
        if zero_decision_reason == "strategy_filters_too_strict":
            return "signal_rules_too_strict"
        if zero_decision_reason in {"no_qualifying_setups_in_window", "unknown_zero_decision_reason"}:
            return "no_usable_signals"
        return "no_usable_signals"

    def _next_required_action_for_no_progress(
        self,
        *,
        base_strategy_id: str,
        profile_id: str,
        timeframe: str,
        classification: str,
        missing_required_fields: list[str],
    ) -> str:
        if classification == "missing_required_features":
            if (
                str(base_strategy_id).startswith("crypto_")
                and timeframe == "15Min"
                and any(field in {"vwap", "volume_ratio_20", "atr_pct_20", "movement_pct"} for field in missing_required_fields)
            ):
                return "compute_crypto_15Min_vwap_features"
            return "compute_required_replay_features"
        if classification == "signal_rules_too_strict":
            if base_strategy_id == "crypto_research.liquidation_wick_reclaim":
                return "widen_liquidation_wick_reclaim_signal_research_only"
            return "widen_signal_generation_research_only"
        if classification == "insufficient_history":
            if str(base_strategy_id).startswith("crypto_"):
                return f"backfill_or_resample_crypto_{timeframe}_bars"
            return "backfill_or_resample_market_history"
        if classification == "variant_research_not_consumed":
            return "send_to_diagnosis"
        if classification == "runtime_blocked":
            return "optimise_or_precompute_replay_dataset"
        if classification == "coverage_unproven":
            return "replay_full_available_history"
        return "return_to_expansion_planner"

    def _no_progress_reason(
        self,
        *,
        classification: str,
        runtime_blocker: str,
        missing_required_fields: list[str],
        eligible_replay_timestamps_count: int,
        observed_candidate_count: int,
    ) -> str:
        if classification == "runtime_blocked":
            return f"variant research runtime blocked by {runtime_blocker or 'historical_bar_read_timeout'}"
        if classification == "coverage_unproven":
            return "generated replay coverage is unproven and must be rerun against full available history"
        if classification == "missing_required_features":
            return f"required replay features missing: {', '.join(missing_required_fields)}"
        if classification == "insufficient_history":
            return (
                "history coverage was too thin to open any eligible replay windows"
                if eligible_replay_timestamps_count <= 0
                else "history coverage remained insufficient for this replay window"
            )
        if classification == "signal_rules_too_strict":
            return "bounded replay windows existed, but signal filters produced zero eligible signals"
        if classification == "variant_research_not_consumed":
            return "variant research produced nonzero samples and should move to diagnosis instead of another expansion step"
        if observed_candidate_count <= 0:
            return "variant research read history but produced no observed replay candidates"
        return "variant research produced no usable replay decisions after evaluating observed candidates"

    def _metrics_fingerprint(self, evaluation: dict[str, Any]) -> str:
        if not evaluation:
            return ""
        payload = {
            "sample_size": int(evaluation.get("sample_size", 0) or 0),
            "net_return_after_costs": round(float(evaluation.get("net_return_after_costs", 0.0) or 0.0), 6),
            "win_rate": round(float(evaluation.get("win_rate", 0.0) or 0.0), 6),
            "drawdown": (
                round(float(evaluation.get("drawdown", 0.0) or 0.0), 6)
                if evaluation.get("drawdown") is not None
                else None
            ),
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:24]

    def _diagnostic_warning(
        self,
        *,
        variant_id: str,
        baseline_variant_id: str,
        params_hash: str,
        baseline_params_hash: str,
        decision_set_hash: str,
        baseline_decision_set_hash: str,
        metrics_fingerprint: str,
        baseline_metrics_fingerprint: str,
    ) -> str:
        if not variant_id or variant_id == baseline_variant_id:
            return ""
        if (
            params_hash
            and baseline_params_hash
            and params_hash != baseline_params_hash
            and decision_set_hash
            and decision_set_hash == baseline_decision_set_hash
            and metrics_fingerprint
            and metrics_fingerprint == baseline_metrics_fingerprint
        ):
            return "params_differ_but_decisions_and_metrics_match"
        if (
            params_hash
            and baseline_params_hash
            and params_hash != baseline_params_hash
            and decision_set_hash
            and decision_set_hash == baseline_decision_set_hash
        ):
            return "params_differ_but_decision_set_matches_baseline"
        return ""

    def _dataset_id(self, *, profile: StrategyProfile, timeframe: str) -> str:
        prefix = "historical_crypto_bars" if "crypto" in set(profile.asset_classes) else "historical_equity_bars"
        return f"{prefix}:{timeframe}:{max(1, self.config.historical_replay_default_days)}d"

    def _strategy_for_profile(self, profile: StrategyProfile):
        for strategy in build_strategy_registry():
            for candidate_profile in strategy.build_profiles(self.config):
                if candidate_profile.strategy_id == profile.strategy_id and candidate_profile.profile_id == profile.profile_id:
                    return strategy
                if (
                    candidate_profile.strategy_id == profile.strategy_id
                    and str(candidate_profile.family or "") == str(profile.family or "")
                ):
                    return strategy
                if (
                    str(candidate_profile.family or "") == str(profile.strategy_id or "")
                    and str(candidate_profile.family or "") == str(profile.family or "")
                ):
                    return strategy
        raise ValueError(f"Unsupported strategy/profile: {profile.strategy_id}/{profile.profile_id}")

    def _variant_specs_for_profile(self, profile: StrategyProfile) -> list[tuple[str, dict[str, Any]]]:
        if profile.strategy_id == "crypto_momentum.trend":
            return [
                ("higher_entry_movement_020", {"min_movement_pct": 0.20}),
                ("higher_entry_movement_025", {"min_movement_pct": 0.25}),
                ("lower_max_movement_200", {"max_movement_pct": 2.0}),
                ("higher_discovery_30", {"min_discovery_score": 3.0}),
                ("higher_trade_count_3", {"min_trade_count": 3}),
                ("wider_stop_115_tp_220", {"stop_loss_pct": round(profile.stop_loss_pct * 1.15, 6), "target_multiple": round(profile.target_multiple + 0.2, 6)}),
                ("tighter_stop_090_tp_180", {"stop_loss_pct": round(max(0.005, profile.stop_loss_pct * 0.9), 6), "target_multiple": round(max(1.5, profile.target_multiple - 0.2), 6)}),
                ("holding_window_240", {"holding_window_minutes": 240}),
                ("holding_window_1440", {"holding_window_minutes": 1440}),
            ]
        if str(profile.family or "") == "crypto_pullback":
            return [
                ("deeper_pullback_200", {"max_pullback_pct": 2.0}),
                ("tighter_pullback_150", {"max_pullback_pct": 1.5}),
                ("higher_discovery_35", {"min_discovery_score": 3.5}),
                ("higher_trade_count_4", {"preferred_min_trade_count": 4}),
                ("higher_volume_100k", {"preferred_min_volume_gbp": 100_000.0}),
                ("tighter_spread_020", {"max_spread_pct": 0.20}),
                ("wider_stop_115_tp_220", {"stop_loss_pct": round(profile.stop_loss_pct * 1.15, 6), "target_multiple": round(profile.target_multiple + 0.2, 6)}),
                ("tighter_stop_090_tp_180", {"stop_loss_pct": round(max(0.005, profile.stop_loss_pct * 0.9), 6), "target_multiple": round(max(1.5, profile.target_multiple - 0.2), 6)}),
                ("holding_window_240", {"holding_window_minutes": 240}),
                ("holding_window_1440", {"holding_window_minutes": 1440}),
                ("holding_window_10080", {"holding_window_minutes": 10080}),
            ]
        if str(profile.family or "") == "crypto_research" and profile.profile_id == "dip_rebound":
            return [
                ("shallower_entry_020", {"min_pullback_pct": 0.20}),
                ("deeper_entry_035", {"min_pullback_pct": 0.35}),
                ("deeper_max_pullback_300", {"max_pullback_pct": 3.0}),
                ("tighter_max_pullback_175", {"max_pullback_pct": 1.75}),
                ("higher_discovery_30", {"min_discovery_score": 3.0}),
                ("higher_trade_count_3", {"min_trade_count": 3}),
                ("higher_volume_100k", {"min_volume_gbp": 100_000.0}),
                ("tighter_spread_020", {"max_spread_pct": 0.20}),
                ("wider_stop_115_tp_220", {"stop_loss_pct": round(profile.stop_loss_pct * 1.15, 6), "target_multiple": round(profile.target_multiple + 0.2, 6)}),
                ("tighter_stop_090_tp_180", {"stop_loss_pct": round(max(0.005, profile.stop_loss_pct * 0.9), 6), "target_multiple": round(max(1.5, profile.target_multiple - 0.2), 6)}),
                ("holding_window_240", {"holding_window_minutes": 240}),
                ("holding_window_1440", {"holding_window_minutes": 1440}),
                ("holding_window_4320", {"holding_window_minutes": 4320}),
            ]
        if (
            str(profile.family or "") == "crypto_research"
            and (
                profile.profile_id == "liquidation_wick_reclaim"
                or profile.profile_id.startswith("liquidation_wick_reclaim_")
            )
        ):
            return [
                ("reclaim_body_min_050", {"min_body_reclaim_ratio": 0.50}),
                ("reclaim_body_min_045", {"min_body_reclaim_ratio": 0.45}),
                ("reclaim_body_min_040", {"min_body_reclaim_ratio": 0.40}),
                ("reclaim_body_min_035", {"min_body_reclaim_ratio": 0.35}),
                (
                    "reclaim_close_price_075",
                    {"reclaim_mode": "close_price_reclaim", "min_close_reclaim_ratio": 0.75},
                ),
                (
                    "reclaim_close_price_050",
                    {"reclaim_mode": "close_price_reclaim", "min_close_reclaim_ratio": 0.50},
                ),
                (
                    "reclaim_partial_035",
                    {"reclaim_mode": "partial_reclaim", "min_partial_reclaim_ratio": 0.35},
                ),
                (
                    "reclaim_partial_030",
                    {"reclaim_mode": "partial_reclaim", "min_partial_reclaim_ratio": 0.30},
                ),
                ("reclaim_wick_midpoint", {"reclaim_mode": "wick_midpoint_reclaim"}),
                (
                    "reclaim_next_bar_045",
                    {"reclaim_mode": "next_bar_reclaim", "min_next_bar_reclaim_ratio": 0.45},
                ),
                (
                    "reclaim_next_bar_035",
                    {"reclaim_mode": "next_bar_reclaim", "min_next_bar_reclaim_ratio": 0.35},
                ),
                ("holding_window_240", {"holding_window_minutes": 240}),
            ]
        return [
            ("deeper_pullback_020", {"max_movement_pct": -0.20}),
            ("deeper_pullback_022", {"max_movement_pct": -0.22}),
            ("higher_discovery_45", {"min_discovery_score": 4.5}),
            ("higher_trade_count_50", {"min_trade_count": 50}),
            ("wider_stop_205_tp_185", {"stop_loss_pct": round(profile.stop_loss_pct * 1.14, 6), "target_multiple": round(profile.target_multiple + 0.1, 6)}),
            ("deeper_pullback_020_trade_count_50", {"max_movement_pct": -0.20, "min_trade_count": 50}),
            ("cost_aware_expected_move_025", {"min_expected_net_move_pct": 0.25}),
            ("cost_aware_expected_move_050", {"min_expected_net_move_pct": 0.50}),
            ("cost_aware_expected_move_075", {"min_expected_net_move_pct": 0.75}),
            ("cost_aware_expected_move_100", {"min_expected_net_move_pct": 1.00}),
            ("cost_aware_expected_move_050_trade_count_50", {"min_expected_net_move_pct": 0.50, "min_trade_count": 50}),
            ("cost_aware_expected_move_075_trade_count_75", {"min_expected_net_move_pct": 0.75, "min_trade_count": 75}),
            ("holding_window_240", {"holding_window_minutes": 240}),
            ("holding_window_1440", {"holding_window_minutes": 1440}),
            ("holding_window_10080", {"holding_window_minutes": 10080}),
        ]

    def _evaluation_id(self, *, variant_id: str, replay_id: str, evaluated_at: datetime) -> str:
        payload = f"{variant_id}|{replay_id}|{evaluated_at.isoformat()}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]

    def _mean(self, values: list[float]) -> float:
        return mean(values) if values else 0.0

    def _win_rate(self, outcomes: list[dict[str, Any]]) -> float:
        realized = [float(item.get("realized_return_pct", 0.0) or 0.0) for item in outcomes]
        return (sum(1 for value in realized if value > 0) / len(realized)) if realized else 0.0

    def _to_float(self, value: Any) -> float | None:
        try:
            if value in (None, ""):
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    def _to_datetime(self, value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value
        if value in (None, ""):
            return None
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None

    def _to_int(self, value: Any) -> int | None:
        try:
            if value in (None, ""):
                return None
            return int(value)
        except (TypeError, ValueError):
            return None

    def _is_runtime_budget_blocker(self, exc: Exception) -> bool:
        message = str(exc or "").lower()
        return (
            "lock timeout" in message
            or "statement timeout" in message
            or "canceling statement due to lock timeout" in message
            or "canceling statement due to statement timeout" in message
        )


class StrategyVariantResearchReport:
    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        self.usage_ledger = usage_ledger or UsageLedger(config=self.config)
        self.service = StrategyVariantResearchService(
            config=self.config,
            usage_ledger=self.usage_ledger,
        )

    def build_report(
        self,
        *,
        base_strategy_id: str = "mean_reversion.snapback",
        profile_id: str = "snapback",
        timeframe: str = "15Min",
    ) -> dict[str, Any]:
        definitions = self.usage_ledger.list_strategy_variant_definitions(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        evaluations = self.usage_ledger.list_strategy_variant_evaluations(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
            limit=500,
        )
        latest_by_variant: dict[str, dict[str, Any]] = {}
        for evaluation in evaluations:
            variant_id = str(evaluation.get("variant_id", "") or "")
            if variant_id and variant_id not in latest_by_variant:
                latest_by_variant[variant_id] = evaluation
        baseline_definition = next(
            (item for item in definitions if item.get("generation_reason") == "baseline_profile"),
            None,
        )
        baseline_metrics = latest_by_variant.get(str((baseline_definition or {}).get("variant_id", "") or ""), {})
        baseline_raw = dict(baseline_metrics.get("raw_json", {}) or {})
        baseline_diagnostics = dict(baseline_raw.get("diagnostics", {}) or {})
        ranked = sorted(
            latest_by_variant.values(),
            key=lambda item: (
                float(item.get("net_return_after_costs", 0.0) or 0.0),
                float(item.get("win_rate", 0.0) or 0.0),
                -float(item.get("drawdown", 0.0) or 0.0),
            ),
            reverse=True,
        )
        ordered_for_runtime = []
        if baseline_metrics:
            ordered_for_runtime.append(baseline_metrics)
        ordered_for_runtime.extend(
            item
            for item in ranked
            if str(item.get("variant_id", "") or "") != str((baseline_definition or {}).get("variant_id", "") or "")
        )
        runtime_summary = self.service._research_runtime_summary(  # noqa: SLF001
            evaluations=ordered_for_runtime,
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        ) if ordered_for_runtime else {}
        return {
            "title": "Strategy Variant Research Report",
            "base_strategy_id": base_strategy_id,
            "profile_id": profile_id,
            "timeframe": timeframe,
            **runtime_summary,
            "safe_variable_params": self.service.safe_variable_params(
                base_strategy_id=base_strategy_id,
                profile_id=profile_id,
                timeframe=timeframe,
            ),
            "baseline": {
                "variant_id": (baseline_definition or {}).get("variant_id", ""),
                "params_json": (baseline_definition or {}).get("params_json", {}),
                "metrics": baseline_metrics,
                "data_adequacy": dict(baseline_diagnostics.get("data_adequacy", {}) or {}),
            },
            "variants_generated": max(0, len(definitions) - 1),
            "variants_evaluated": len(latest_by_variant),
            "variants": [
                {
                    "variant_id": item.get("variant_id", ""),
                    "params_json": next(
                        (
                            definition.get("params_json", {})
                            for definition in definitions
                            if definition.get("variant_id") == item.get("variant_id")
                        ),
                        {},
                    ),
                    "sample_size": int(item.get("sample_size", 0) or 0),
                    "gross_return_before_costs": float(item.get("gross_return", 0.0) or 0.0),
                    "net_return_after_costs": float(item.get("net_return_after_costs", 0.0) or 0.0),
                    "average_winner": float(item.get("average_winner") or (dict(item.get("raw_json", {}) or {}).get("average_winner", 0.0)) or 0.0),
                    "average_loser": float(item.get("average_loser") or (dict(item.get("raw_json", {}) or {}).get("average_loser", 0.0)) or 0.0),
                    "win_rate": float(item.get("win_rate", 0.0) or 0.0),
                    "drawdown": item.get("drawdown"),
                    "gross_positive_net_negative_count": int(
                        item.get("gross_positive_net_negative_count")
                        or (dict(item.get("raw_json", {}) or {}).get("gross_positive_net_negative_count", 0))
                        or 0
                    ),
                    "target_hit_count": int((dict(item.get("raw_json", {}) or {}).get("target_hit_count", 0)) or 0),
                    "stop_hit_count": int((dict(item.get("raw_json", {}) or {}).get("stop_hit_count", 0)) or 0),
                    "time_exit_count": int((dict(item.get("raw_json", {}) or {}).get("time_exit_count", 0)) or 0),
                    "symbols_tested": list(item.get("symbols_tested", []) or []),
                    "data_adequacy": dict((dict(item.get("raw_json", {}) or {}).get("diagnostics", {}) or {}).get("data_adequacy", {}) or {}),
                    "beats_baseline": bool(item.get("beats_baseline")),
                    "beats_thresholds": bool(item.get("beats_thresholds")),
                    "recommended_status": str(item.get("recommended_status", "pending") or "pending"),
                }
                for item in ranked
            ],
            "safety_statement": "Research-only. No paper or live approval has been changed.",
        }

    def render(
        self,
        *,
        base_strategy_id: str = "mean_reversion.snapback",
        profile_id: str = "snapback",
        timeframe: str = "15Min",
    ) -> str:
        report = self.build_report(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        lines = [
            str(report["title"]),
            f"base_strategy={report['base_strategy_id']} | profile={report['profile_id']} | timeframe={report['timeframe']}",
            f"baseline_variant_id={report['baseline'].get('variant_id', '-')}",
            (
                "baseline_metrics="
                f"gross_return_before_costs={report['baseline'].get('metrics', {}).get('gross_return', 0.0)}"
                f" | gross_positive_net_negative={report['baseline'].get('metrics', {}).get('gross_positive_net_negative_count', 0)}"
                f" | "
                f"net_return_after_costs={report['baseline'].get('metrics', {}).get('net_return_after_costs', 0.0)}"
                f" | average_winner={report['baseline'].get('metrics', {}).get('average_winner', 0.0)}"
                f" | average_loser={report['baseline'].get('metrics', {}).get('average_loser', 0.0)}"
                f" | win_rate={report['baseline'].get('metrics', {}).get('win_rate', 0.0)}"
                f" | sample_size={report['baseline'].get('metrics', {}).get('sample_size', 0)}"
            ),
            f"variants_generated={report['variants_generated']} | variants_evaluated={report['variants_evaluated']}",
            "Replay Feature Parity",
            (
                "required_features="
                + ",".join(
                    str(item.get("feature", "") or "")
                    for item in (report.get("feature_parity_check", {}) or {}).get("required_features", [])
                    if str(item.get("feature", "") or "")
                )
                or "required_features=-"
            ),
            (
                "available_features="
                f"{','.join((report.get('feature_parity_check', {}) or {}).get('available_features', []) or []) or '-'}"
                f" | missing_features={','.join((report.get('feature_parity_check', {}) or {}).get('missing_features', []) or []) or '-'}"
                f" | partial_missing_features={','.join((report.get('feature_parity_check', {}) or {}).get('partial_missing_features', []) or []) or '-'}"
                f" | missing_features_caused_zero_setups={(report.get('feature_parity_check', {}) or {}).get('missing_features_caused_zero_setups', '-')}"
            ),
            "Signal Funnel",
            (
                f"bars_loaded={(report.get('signal_funnel', {}) or {}).get('bars_loaded', 0)}"
                f" | feature_rows_available={(report.get('signal_funnel', {}) or {}).get('feature_rows_available', 0)}"
                f" | initial_wick_liquidation_condition={(report.get('signal_funnel', {}) or {}).get('initial_wick_liquidation_condition', 0)}"
                f" | reclaim_condition={(report.get('signal_funnel', {}) or {}).get('reclaim_condition', 0)}"
                f" | volume_vwap_atr_filters={(report.get('signal_funnel', {}) or {}).get('volume_vwap_atr_filters', 0)}"
                f" | final_replay_candidates={(report.get('signal_funnel', {}) or {}).get('final_replay_candidates', 0)}"
                f" | first_zero_stage={(report.get('signal_funnel', {}) or {}).get('first_zero_stage', '-') or '-'}"
            ),
            (
                "initial_condition_distribution="
                f"{json.dumps((report.get('signal_funnel', {}) or {}).get('initial_condition_distribution', {}), sort_keys=True, default=str)}"
            ),
            (
                "filter_stage_follow_on_research="
                f"{json.dumps(report.get('filter_stage_follow_on_research', {}) or {}, sort_keys=True, default=str)}"
            ),
            "Top Variants",
        ]
        for item in report["variants"][:10]:
            lines.append(
                f"- variant_id={item['variant_id']} | sample_size={item['sample_size']} | "
                f"gross_return_before_costs={item['gross_return_before_costs']} | "
                f"net_return_after_costs={item['net_return_after_costs']} | average_winner={item['average_winner']} | average_loser={item['average_loser']} | "
                f"win_rate={item['win_rate']} | drawdown={item['drawdown']} | gross_positive_net_negative={item['gross_positive_net_negative_count']} | "
                f"target_hit_count={item['target_hit_count']} | stop_hit_count={item['stop_hit_count']} | time_exit_count={item['time_exit_count']} | "
                f"beats_baseline={'yes' if item['beats_baseline'] else 'no'} | "
                f"beats_thresholds={'yes' if item['beats_thresholds'] else 'no'} | "
                f"recommended_status={item['recommended_status']} | symbols_tested={','.join(item['symbols_tested']) or '-'} | "
                f"params_json={json.dumps(item['params_json'], sort_keys=True)}"
            )
        lines.append(report["safety_statement"])
        return "\n".join(lines)


class StrategyVariantDiagnosticsReport:
    def __init__(
        self,
        *,
        config: RuntimeConfig | None = None,
        usage_ledger: UsageLedger | None = None,
    ) -> None:
        self.config = config or load_runtime_config()
        self.usage_ledger = usage_ledger or UsageLedger(config=self.config)
        self.service = StrategyVariantResearchService(
            config=self.config,
            usage_ledger=self.usage_ledger,
        )

    def build_report(
        self,
        *,
        base_strategy_id: str = "mean_reversion.snapback",
        profile_id: str = "snapback",
        timeframe: str = "15Min",
    ) -> dict[str, Any]:
        return self.service.diagnose_variants(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )

    def render(
        self,
        *,
        base_strategy_id: str = "mean_reversion.snapback",
        profile_id: str = "snapback",
        timeframe: str = "15Min",
    ) -> str:
        report = self.build_report(
            base_strategy_id=base_strategy_id,
            profile_id=profile_id,
            timeframe=timeframe,
        )
        lines = [
            str(report.get("title", "Strategy Variant Diagnostics")),
            f"base_strategy={report.get('base_strategy_id', '-')}"
            f" | profile={report.get('profile_id', '-')}"
            f" | timeframe={report.get('timeframe', '-')}",
            f"baseline_variant_id={report.get('baseline_variant_id', '-')}"
            f" | baseline_params_hash={report.get('baseline_params_hash', '-') or '-'}",
        ]
        for item in report.get("rows", []) or []:
            lines.append(
                f"- variant_id={item.get('variant_id', '-')}"
                f" | params_hash={item.get('params_hash', '-')}"
                f" | generated_signal_count={int(item.get('generated_signal_count', 0) or 0)}"
                f" | generated_proposal_count={int(item.get('generated_proposal_count', 0) or 0)}"
                f" | usable_decision_count={int(item.get('usable_decision_count', 0) or 0)}"
                f" | rejected_by_param_filter_count={int(item.get('rejected_by_param_filter_count', 0) or 0)}"
                f" | decision_set_hash={item.get('decision_set_hash', '-') or '-'}"
                f" | decision_set_differs_from_baseline={'yes' if item.get('decision_set_differs_from_baseline') else 'no'}"
                f" | metrics_differ_from_baseline={'yes' if item.get('metrics_differ_from_baseline') else 'no'}"
                f" | warning={item.get('warning', '-') or '-'}"
            )
        lines.append(str(report.get("safety_statement", "")))
        return "\n".join(lines)
